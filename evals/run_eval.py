from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

from evals.harness import compare, load_cases, passes, summarize  # noqa: E402


class CapturedApplicant:
    def __init__(self) -> None:
        self.saved: Optional[Dict[str, Any]] = None

    async def insert_full_applicant(self, job_id: str, **fields: Any) -> Dict[str, Any]:
        self.saved = dict(fields, job_id=job_id)
        return self.saved


class LocalOnlyStorage:
    def upload_bytes(self, data: bytes, key: str, mime: str) -> str:
        return f"eval://{key}"

    def delete_uri(self, uri: str) -> None:
        return None


def _files(case: Dict[str, Any]) -> List[tuple]:
    folder = Path(case["_dir"])
    return [(Path(name).name, (folder / name).read_bytes(), "") for name in case["files"]]


async def _run_case(extraction: Any, capture: CapturedApplicant, case: Dict[str, Any]) -> tuple:
    capture.saved = None
    try:
        await extraction.create_applicant_from_files(case["job"], _files(case))
        return capture.saved, None
    except Exception as exc:  # noqa: BLE001 - one broken case is reported, never stops the run
        return None, f"{type(exc).__name__}: {exc}"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Score the applicant AI check against hand-labelled cases.")
    parser.add_argument("--cases", default=str(BACKEND / "evals" / "cases"))
    parser.add_argument("--repeat", type=int, default=1, help="run every case this many times to spot flip-flops")
    parser.add_argument("--min-accuracy", type=float, default=0.9)
    parser.add_argument("--max-false-passes", type=int, default=0)
    parser.add_argument("--report-dir", default=str(BACKEND / "evals" / "reports"))
    args = parser.parse_args(argv)

    load_dotenv(BACKEND / ".env")
    from talentdesk.bootstrap import wire

    wire()
    from talentdesk.application import extraction
    from talentdesk.application.ports import persistence, storage
    from talentdesk.application.ports.llm import model_name
    from talentdesk.application.prompts import APPLICANT_BATCH_EXTRACTION_PROMPT, prompt_version
    from talentdesk.domain import scoring

    capture = CapturedApplicant()
    persistence.database.bind(capture)
    storage.files.bind(LocalOnlyStorage())

    cases = load_cases(Path(args.cases))
    if not cases:
        print(f"No cases found in {args.cases}")
        return 2
    results = []
    for case in cases:
        for run in range(1, args.repeat + 1):
            saved, error = asyncio.run(_run_case(extraction, capture, case))
            result = compare(case, saved, run=run, error=error)
            results.append(result)
            mark = "ERROR" if error else ("ok" if not result.wrong else "WRONG " + ",".join(result.wrong))
            print(f"{case['id']} run {run}: {mark}")

    summary = summarize(results)
    report = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": model_name(pro=True),
        "prompt": "applicant_batch_extraction",
        "promptVersion": prompt_version(APPLICANT_BATCH_EXTRACTION_PROMPT),
        "scoringVersion": scoring.SCORING_VERSION,
        "summary": summary,
        "results": [asdict(r) for r in results],
    }
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    out = report_dir / f"eval-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Report: {out}")
    ok = passes(summary, args.min_accuracy, args.max_false_passes)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
