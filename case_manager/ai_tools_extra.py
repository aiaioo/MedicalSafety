"""Two things Claude asks the app to do for it in the AI workspace: read a page on a medical or legal site, and run a
Python script in the sandbox (ai_sandbox/sandbox.py)."""

from __future__ import annotations

import html
import io
import json
import os
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import ai_report

SANDBOX = os.environ.get("CASE_AI_SANDBOX", "/run/case-ai-sandbox.sock")
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_URL = 400
CHUNK = 20_000
_ALLOWED = re.compile(ai_report._SITES)


class Unavailable(Exception):
    """Why it couldn't be done, in words for Claude."""


def allowed(url: str) -> bool:
    return len(url) <= MAX_URL and bool(_ALLOWED.fullmatch(url.rstrip("/.") + ("" if urllib.parse.urlsplit(url).path
                                                                               .strip("/") else "/x")))


class _SameSites(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise Unavailable("The page redirects to a site that may not be fetched.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Words(HTMLParser):
    SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form"}

    def __init__(self):
        super().__init__()
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def _download(url: str) -> tuple[bytes, str, str]:
    """(the bytes, their type, their charset) of a page that may be fetched."""
    if not allowed(url):
        raise Unavailable("Only https pages on the medical and legal sites that links are allowed to can be fetched "
                          "(government, PubMed Central, WHO, NICE, doi.org and the Indian legal sites).")
    opener = urllib.request.build_opener(_SameSites)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "case-literature"}), timeout=30) as r:
            data = r.read(MAX_PAGE_BYTES + 1)
            kind = r.headers.get_content_type()
            charset = r.headers.get_content_charset() or "utf-8"
    except (OSError, ValueError) as exc:
        raise Unavailable(f"The page could not be fetched ({type(exc).__name__}).") from exc
    if len(data) > MAX_PAGE_BYTES:
        raise Unavailable("The page is too large.")
    return data, kind, charset


def _words(data: bytes, charset: str) -> str:
    words = _Words()
    words.feed(data.decode(charset if charset.lower() != "unknown" else "utf-8", "replace"))
    return "".join(words.parts)


def _tidied(text: str) -> str:
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t\r]+", " ", text)).strip()


def as_pdf(url: str, title: str) -> tuple[bytes, bool]:
    """(a PDF to keep, whether it holds only the page's words): the file itself where the address is one."""
    data, kind, charset = _download(url)
    if data[:5] == b"%PDF-":
        return data, False
    text = _tidied(_words(data, charset))[:300_000]
    if kind == "application/pdf" or len(text) < 200:
        raise Unavailable("There is nothing there worth saving. Give the link instead.")
    import fitz
    head = f"<h3>{html.escape(title)}</h3><p><i>The words of the web page at {html.escape(url)}, not a copy of its layout.</i></p>"
    story = fitz.Story(html=head + "".join(f"<p>{html.escape(line)}</p>" for line in text.split("\n")))
    out, page, more = io.BytesIO(), fitz.paper_rect("a4"), 1
    writer = fitz.DocumentWriter(out)
    while more:
        device = writer.begin_page(page)
        more, _ = story.place(page + (54, 54, -54, -54))
        story.draw(device)
        writer.end_page()
    writer.close()
    return out.getvalue(), True


def fetch(url: str, start: int = 0) -> str:
    """The words of a web page or PDF, `CHUNK` characters from `start`."""
    data, kind, charset = _download(url)
    if kind == "application/pdf" or data[:5] == b"%PDF-":
        from pypdf import PdfReader
        try:
            text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data), strict=False).pages[:150])
        except Exception as exc:
            raise Unavailable("The PDF could not be read.") from exc
    else:
        text = _words(data, charset)
    text = _tidied(text)
    more = f"\n(… {len(text) - start - CHUNK} characters more: ask again with start={start + CHUNK})" \
        if len(text) > start + CHUNK else ""
    return (text[start:start + CHUNK] or "(nothing there)") + more


def can_run_python() -> bool:
    return os.path.exists(SANDBOX)


def run_python(code: str, pages: dict, titles: dict) -> str:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(75)
        conn.connect(SANDBOX)
        conn.sendall((json.dumps({"code": code, "pages": pages, "titles": titles}) + "\n").encode("utf-8"))
        with conn.makefile("rb") as f:
            reply = f.readline(1_000_000)
    except ConnectionResetError:
        reply = b""
    except OSError as exc:
        raise Unavailable(f"The script could not be run ({type(exc).__name__}).") from exc
    finally:
        conn.close()
    if not reply:
        raise Unavailable("The script was stopped: it took too long or too much memory.")
    return json.loads(reply)["output"] or "(it printed nothing)"
