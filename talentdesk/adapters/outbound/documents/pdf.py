from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import fitz

logger = logging.getLogger("talentdesk.adapters.outbound.documents.pdf")

_SCANNED_PAGE_CHARS = 50
_OCR_PAGES_PER_CALL = 15
_OCR_WORKERS = 4

_AR_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")
_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
_NON_WORD = re.compile(r"[\W_]+")
_ARABIC = re.compile(r"[؀-ۿ]")
_MIN_SCORE = 0.55
_MAX_SNIPPET_TOKENS = 400


def _find_soffice() -> Optional[str]:
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    for path in (
        "/usr/bin/soffice",
        "/usr/bin/libreoffice",
        "/usr/lib/libreoffice/program/soffice",
        "C:\\Program Files\\LibreOffice\\program\\soffice.exe",
    ):
        if os.path.isfile(path):
            return path
    return None


def convert_office_to_pdf(data: bytes, ext: str) -> bytes:
    soffice = _find_soffice()
    if not soffice:
        logger.warning("LibreOffice not available; skipping %s-to-pdf conversion.", ext)
        return b""

    with tempfile.TemporaryDirectory(prefix="talentdesk_docx_") as td:
        work = Path(td)
        profile = work / "lo_profile"
        profile.mkdir(parents=True, exist_ok=True)
        in_path = work / f"document{ext if ext.startswith('.') else '.' + ext}"
        in_path.write_bytes(data)

        env = os.environ.copy()
        env["HOME"] = str(work)
        env["TMPDIR"] = str(work)

        cmd = [
            soffice,
            "--headless",
            "--nologo",
            "--nofirststartwizard",
            "--norestore",
            f"-env:UserInstallation=file://{profile.as_posix()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(work),
            str(in_path),
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90, env=env)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.error("LibreOffice conversion did not finish: %s", exc)
            return b""
        if proc.returncode != 0:
            logger.error(
                "LibreOffice conversion failed: %s",
                proc.stderr.decode("utf-8", errors="replace"),
            )
            return b""

        out_path = work / "document.pdf"
        return out_path.read_bytes() if out_path.is_file() else b""


def _digital_words(page: "fitz.Page") -> List[Tuple[float, float, float, float, str]]:
    m = page.rotation_matrix if page.rotation else None
    words = []
    for w in page.get_text("words") or []:
        if len(w) >= 5 and str(w[4]).strip():
            r = fitz.Rect(w[:4]) * m if m else fitz.Rect(w[:4])
            words.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1), str(w[4])))
    return words


def _split_pdf(doc: "fitz.Document", page_indexes: List[int]) -> List[Tuple[List[int], bytes]]:
    parts = []
    for i in range(0, len(page_indexes), _OCR_PAGES_PER_CALL):
        idxs = page_indexes[i : i + _OCR_PAGES_PER_CALL]
        sub = fitz.open()
        for j in idxs:
            sub.insert_pdf(doc, from_page=j, to_page=j)
        parts.append((idxs, sub.tobytes()))
        sub.close()
    return parts


def _gcp_ocr_pages(pdf_part: bytes) -> List[Tuple[str, List[Tuple[float, float, float, float, str]]]]:
    from talentdesk.adapters.outbound.ocr import document_ai as gcp

    client, name = gcp._get_docai_client()
    if not client or not name:
        return []
    request = gcp.documentai.ProcessRequest(
        name=name,
        raw_document=gcp.documentai.RawDocument(content=pdf_part, mime_type="application/pdf"),
        imageless_mode=True,
    )
    document = client.process_document(request=request, timeout=gcp._chunk_timeout_sec()).document
    full = document.text or ""
    out: List[Tuple[str, List[Tuple[float, float, float, float, str]]]] = []

    for page in document.pages or []:
        page_text = ""
        if page.layout and page.layout.text_anchor and page.layout.text_anchor.text_segments:
            page_text = "".join(
                full[int(s.start_index) : int(s.end_index)] for s in page.layout.text_anchor.text_segments
            )
        words: List[Tuple[float, float, float, float, str]] = []
        for token in page.tokens or []:
            anc = token.layout.text_anchor if token.layout else None
            verts = (
                token.layout.bounding_poly.normalized_vertices if (token.layout and token.layout.bounding_poly) else []
            )
            if not anc or not anc.text_segments or not verts:
                continue
            tok_txt = "".join(full[int(s.start_index) : int(s.end_index)] for s in anc.text_segments).strip()
            if not tok_txt:
                continue
            xs = [float(v.x) for v in verts]
            ys = [float(v.y) for v in verts]
            words.append((min(xs), min(ys), max(xs), max(ys), tok_txt))
        out.append((page_text, words))
    return out


def _azure_ocr_pages(pdf_part: bytes) -> List[Tuple[str, List[Tuple[float, float, float, float, str]]]]:
    from talentdesk.adapters.outbound.ocr import azure_document_intelligence as az

    client = az.AzureOCRProvider()._client()
    with az._analyze_semaphore():
        az._wait_for_analyze_slot()
        poller = az._begin_analyze_document(client, az._model_id(), pdf_part)
    result = az._poller_result(poller)
    out = []
    for page in getattr(result, "pages", None) or []:
        pw, ph = float(page.width or 1), float(page.height or 1)
        words = []
        for w in page.words or []:
            poly = list(w.polygon or [])
            if not w.content or len(poly) < 8:
                continue
            xs, ys = poly[0::2], poly[1::2]
            words.append((min(xs) / pw, min(ys) / ph, max(xs) / pw, max(ys) / ph, w.content))
        text = "\n".join(line.content for line in (page.lines or []) if line.content)
        out.append((text, words))
    return out


def _ocr_scanned_pages(
    doc: "fitz.Document", scanned: List[int]
) -> Dict[int, Tuple[str, List[Tuple[float, float, float, float, str]]]]:
    from talentdesk.cloud import is_azure

    run = _azure_ocr_pages if is_azure() else _gcp_ocr_pages
    results: Dict[int, Tuple[str, List[Tuple[float, float, float, float, str]]]] = {}
    parts = _split_pdf(doc, scanned)

    def _run_part(part_tuple: Tuple[List[int], bytes]):
        idxs, chunk_bytes = part_tuple
        for attempt in (1, 2):
            try:
                ocr_pages = run(chunk_bytes)
                if ocr_pages or attempt == 2:
                    return idxs, ocr_pages
            except Exception as exc:
                logger.warning("Cloud OCR chunk failed (try %d): %s", attempt, exc)
            if attempt == 1:
                time.sleep(2)
        return idxs, []

    with ThreadPoolExecutor(max_workers=_OCR_WORKERS) as pool:
        for idxs, ocr_pages in pool.map(_run_part, parts):
            for local_i, p_idx in enumerate(idxs):
                if local_i >= len(ocr_pages):
                    continue
                txt, norm_words = ocr_pages[local_i]
                page = doc[p_idx]
                w, h = float(page.rect.width), float(page.rect.height)
                denorm = [(x0 * w, y0 * h, x1 * w, y1 * h, t) for x0, y0, x1, y1, t in norm_words]
                results[p_idx] = (txt, denorm)
    return results


def extract_pdf_layout(pdf_bytes: bytes) -> Tuple[str, List[Tuple[int, str]], List[Dict[str, Any]]]:
    full_text, pages_text, layout, _failed = extract_pdf_layout_checked(pdf_bytes)
    return full_text, pages_text, layout


def extract_pdf_layout_checked(pdf_bytes: bytes) -> Tuple[str, List[Tuple[int, str]], List[Dict[str, Any]], List[int]]:
    failed: List[int] = []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pages_text: List[Tuple[int, str]] = []
        layout: List[Dict[str, Any]] = []
        scanned: List[int] = []
        for idx, page in enumerate(doc):
            txt = page.get_text("text") or ""
            pages_text.append((idx + 1, txt))
            layout.append(
                {
                    "page": idx + 1,
                    "width": round(page.rect.width, 2),
                    "height": round(page.rect.height, 2),
                    "rotation": page.rotation,
                    "words": _digital_words(page),
                }
            )
            if len(txt.strip()) < _SCANNED_PAGE_CHARS:
                scanned.append(idx)

        if scanned:
            logger.info("%d/%d page(s) look scanned; invoking cloud OCR.", len(scanned), len(doc))
            done = _ocr_scanned_pages(doc, scanned)
            for j, (text, words) in done.items():
                pages_text[j] = (j + 1, text)
                layout[j]["words"] = words
            failed = [j + 1 for j in scanned if j not in done]
    finally:
        doc.close()

    full_text = "\n\n--- PAGE BREAK ---\n\n".join(f"[PAGE {pno}]\n{ptxt}" for pno, ptxt in pages_text if ptxt.strip())
    return full_text, pages_text, layout, failed


def _norm_token(tok: str) -> str:
    t = unicodedata.normalize("NFKC", tok).casefold()
    t = _NON_WORD.sub("", _AR_DIACRITICS.sub("", t).translate(_AR_FOLD))
    if t and _ARABIC.search(t):
        t = min(t, t[::-1])
    return t


def _page_keys(page: Dict[str, Any]) -> List[Tuple[str, int]]:
    if "_keys" not in page:
        page["_keys"] = [(k, i) for i, w in enumerate(page["words"]) if (k := _norm_token(w[4]))]
    return page["_keys"]


def _match(page: Dict[str, Any], snip: List[str]) -> Optional[Tuple[int, int, int, int]]:
    keys = _page_keys(page)
    if not keys:
        return None
    sm = SequenceMatcher(None, [k for k, _ in keys], snip, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size]
    if not blocks:
        return None
    i = max(range(len(blocks)), key=lambda n: blocks[n].size)
    lo = hi = i
    while lo > 0 and blocks[lo].a - (blocks[lo - 1].a + blocks[lo - 1].size) <= 6:
        lo -= 1
    while hi < len(blocks) - 1 and blocks[hi + 1].a - (blocks[hi].a + blocks[hi].size) <= 6:
        hi += 1
    matched = sum(b.size for b in blocks[lo : hi + 1])
    first_word = keys[blocks[lo].a][1]
    last_word = keys[blocks[hi].a + blocks[hi].size - 1][1]
    return matched, first_word, last_word, blocks[hi].b + blocks[hi].size


def _line_boxes(page: Dict[str, Any], first: int, last: int, label: str) -> List[Dict[str, Any]]:
    words = page["words"][first : last + 1]
    a0, a1 = (0, 2) if page.get("rotation") in (90, 270) else (1, 3)
    lines: List[List[float]] = []
    for w in words:
        x0, y0, x1, y1 = w[:4]
        if lines:
            cur = lines[-1]
            if abs((w[a0] + w[a1]) / 2 - (cur[a0] + cur[a1]) / 2) <= max(2.0, 0.5 * (cur[a1] - cur[a0])):
                lines[-1] = [min(cur[0], x0), min(cur[1], y0), max(cur[2], x1), max(cur[3], y1)]
                continue
        lines.append([x0, y0, x1, y1])
    return [
        {
            "page": page["page"],
            "x": round(x0, 1),
            "y": round(y0, 1),
            "width": round(x1 - x0, 1),
            "height": round(y1 - y0, 1),
            "page_width": page["width"],
            "page_height": page["height"],
            "text": label,
        }
        for x0, y0, x1, y1 in lines
    ]


def find_text_bounding_boxes(
    layout: List[Dict[str, Any]],
    search_snippet: str,
    page_hint: Optional[int] = None,
) -> List[Dict[str, Any]]:
    if not layout or not search_snippet:
        return []
    snip = [k for k in (_norm_token(t) for t in search_snippet.split()) if k][:_MAX_SNIPPET_TOKENS]
    if not snip:
        return []
    need = 1.0 if len(snip) < 4 else _MIN_SCORE

    n_pages = len(layout)
    near: List[int] = []
    if page_hint and 1 <= page_hint <= n_pages:
        for d in (0, 1, -1, 2, -2):
            p = page_hint + d
            if 1 <= p <= n_pages and p not in near:
                near.append(p)

    def _best(pages: List[int]) -> Tuple[float, Optional[int], Optional[Tuple[int, int, int, int]]]:
        best: Tuple[float, Optional[int], Optional[Tuple[int, int, int, int]]] = (0.0, None, None)
        for p in pages:
            m = _match(layout[p - 1], snip)
            if m and m[0] / len(snip) > best[0]:
                best = (m[0] / len(snip), p, m)
        return best

    score, pno, m = _best(near)
    if score < need:
        score2, pno2, m2 = _best([p for p in range(1, n_pages + 1) if p not in near])
        if score2 > score:
            score, pno, m = score2, pno2, m2

    if pno is None or m is None:
        return []

    label = re.sub(r"\s+", " ", search_snippet.strip())[:80]
    page = layout[pno - 1]
    matched, first, last, consumed = m
    boxes = _line_boxes(page, first, last, label)

    rest = snip[consumed:]
    if len(rest) >= 3 and pno < n_pages and last >= len(page["words"]) - 8:
        nxt = layout[pno]
        m_next = _match(nxt, rest)
        if m_next and m_next[1] <= 40 and m_next[0] / len(rest) >= _MIN_SCORE:
            matched += m_next[0]
            boxes += _line_boxes(nxt, m_next[1], m_next[2], label)

    if matched / len(snip) < need:
        return []
    return boxes


def locate_cv_sections(
    layout: List[Dict[str, Any]],
    sections: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    for sec in sections:
        excerpt = sec.get("source_excerpt") or " ".join(
            str(f.get("value") or "") for f in sec.get("fields", []) if f.get("value")
        )
        sec_boxes = find_text_bounding_boxes(layout, excerpt, page_hint=sec.get("page_number"))
        sec["bounding_boxes"] = sec_boxes
        if sec_boxes:
            sec["page_number"] = sec_boxes[0]["page"]

        for field in sec.get("fields", []):
            val = str(field.get("value") or "").strip()
            if not val:
                field["bounding_boxes"] = []
                continue
            f_boxes = find_text_bounding_boxes(layout, val, page_hint=sec.get("page_number"))
            field["bounding_boxes"] = f_boxes
            if f_boxes:
                field["page_number"] = f_boxes[0]["page"]
    return sections
