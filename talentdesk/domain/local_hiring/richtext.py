from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import List

_KEEP = {
    "p",
    "br",
    "b",
    "strong",
    "u",
    "em",
    "i",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
    "blockquote",
}
_AS_PARAGRAPH = {"div", "h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCKS = {"p", "li", "td", "th", "blockquote", "ul", "ol", "table"}
_SKIP = {"script", "style", "xml", "head", "title", "noscript"}
_LINE_BREAKS = {"br", "p", "div", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}


class _Reader(HTMLParser):
    def __init__(self, *, as_html: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.as_html = as_html
        self.out: List[str] = []
        self.open: List[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        tag = tag.lower()
        if tag in _SKIP:
            self.skipping += 1
            return
        if self.skipping:
            return
        if not self.as_html:
            if tag in _LINE_BREAKS:
                self.out.append("\n")
            return
        tag = "p" if tag in _AS_PARAGRAPH else tag
        if tag == "br":
            self.out.append("<br>")
        elif tag in _KEEP:
            self.out.append(f'<{tag} dir="auto">' if tag in _BLOCKS else f"<{tag}>")
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag.lower() == "br" and not self.skipping:
            self.out.append("<br>" if self.as_html else "\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping:
            return
        if not self.as_html:
            if tag in _LINE_BREAKS:
                self.out.append("\n")
            return
        tag = "p" if tag in _AS_PARAGRAPH else tag
        if tag in self.open:
            while self.open:
                last = self.open.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self.skipping:
            return
        text = data.replace("\xa0", " ")
        self.out.append(html.escape(text, quote=False) if self.as_html else text)

    def result(self) -> str:
        self.close()
        if self.as_html:
            self.out.extend(f"</{tag}>" for tag in reversed(self.open))
            self.open = []
        return "".join(self.out)


def plain_text(raw: str | None) -> str:
    if not raw or not raw.strip():
        return ""
    reader = _Reader(as_html=False)
    reader.feed(raw)
    lines = (_LOST_BULLET_LINE.sub("• ", " ".join(line.split())) for line in reader.result().split("\n"))
    return "\n".join(line for line in lines if line)


_LOST_BULLET_LINE = re.compile(r"^\?\s+")
_LOST_BULLET = re.compile(r'(^|<br>|<(?:p|li|td|th|blockquote) dir="auto">)\s*\?\s+')
_EMPTY_BLOCK = re.compile(r'<(p|li|blockquote|b|strong|u|em|i)(?: dir="auto")?>(?:\s|<br>)*</\1>')
_SPACE_RUN = re.compile(r"[ \t\r\n]+")


def safe_html(raw: str | None) -> str:
    if not raw or not raw.strip():
        return ""
    reader = _Reader(as_html=True)
    reader.feed(raw)
    out = _SPACE_RUN.sub(" ", reader.result())
    previous = None
    while previous != out:
        previous, out = out, _EMPTY_BLOCK.sub("", out)
    return _LOST_BULLET.sub(r"\1• ", out).strip()
