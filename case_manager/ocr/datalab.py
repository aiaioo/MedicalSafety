"""Datalab's Convert API (https://docs.datalab.to/api-reference/convert-document.md), called directly: their SDK
only takes file paths. The PDF is uploaded once, a chunk at a time, and read back a few pages per request."""

from __future__ import annotations

import io
import logging
import os
import time
from html.parser import HTMLParser
from pathlib import Path

import requests

from .base import OcrEngine, OcrError, Word

log = logging.getLogger(__name__)

API = "https://www.datalab.to/api/v1"
MODE = "accurate"
PAGES_PER_REQUEST = 10  # keeps each result small in memory, and progress moving
TIMEOUT_S = 45 * 60
# For running from a checkout; a server sets DATALAB_API_KEY in its environment.
ENV_FILE = Path(__file__).resolve().parents[2] / "OCR" / ".env"


def _api_key() -> str:
    key = os.environ.get("DATALAB_API_KEY", "")
    if not key and ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            name, _, value = line.strip().partition("=")
            if name == "DATALAB_API_KEY":
                key = value.strip().strip("\"'")
    return key


class _Body:
    """A file as a request body, read a chunk at a time."""

    def __init__(self, f):
        self.f = f
        self.size = f.seek(0, io.SEEK_END)

    def __len__(self):
        return self.size

    def __iter__(self):
        self.f.seek(0)
        while chunk := self.f.read(1 << 18):
            yield chunk


class _Words(HTMLParser):
    """The words of Datalab's HTML: <span data-bbox="x0 y0 x1 y1"> inside an element with data-page-id."""

    def __init__(self):
        super().__init__()
        self.page, self.box, self.text, self.words = 0, None, "", {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "data-page-id" in attrs:
            self.page = int(attrs["data-page-id"])
        if tag == "span" and "data-bbox" in attrs:
            self.box, self.text = [float(v) for v in attrs["data-bbox"].split()], ""

    def handle_data(self, data):
        if self.box:
            self.text += data

    def handle_endtag(self, tag):
        if tag == "span" and self.box:
            if self.text.strip():
                self.words.setdefault(self.page, []).append((self.box, self.text.strip()))
            self.box = None


def words_by_page(result: dict) -> dict[int, list[Word] | None]:
    """A finished Convert result (output_format html,json with word_bboxes): {0-based page: its words}. Pages keep
    their numbers in the whole document when a page_range is asked for."""
    parser = _Words()
    parser.feed(result["html"])
    failed = set((result.get("metadata") or {}).get("failed_pages") or [])
    out = {}
    for page in result["json"]["children"]:
        number = int(page["id"].split("/")[2])  # "/page/<n>/Page/<block>"
        _, _, width, height = page["bbox"]  # gives the scale of the word boxes on the page
        out[number] = None if number in failed else [
            Word(text, x0 / width, y0 / height, x1 / width, y1 / height)
            for (x0, y0, x1, y1), text in parser.words.get(number, [])]
    return out


class DatalabEngine(OcrEngine):
    name = "datalab"
    label = "Datalab (datalab.to)"
    notice = ("This document will be OCR'd with the API of Datalab (datalab.to), an outside company, and will be sent "
              "to them. Datalab may use it to train AI models, and their engineers may even view it. "
              "The Datalab API may not be fully HIPAA compliant.\n\n"
              "If you want it to stay confidential, you must black out all personal information BEFORE you proceed. "
              "What is under a blackout is removed from the copy that is sent; everything else is sent as it is.")

    def available(self) -> bool:
        return bool(_api_key())

    def recognise(self, pdf, pages: list[int]):
        key = _api_key()
        if not key:
            raise OcrError("No Datalab API key is configured")
        headers = {"X-API-Key": key}
        file_id = None
        try:
            # (Progress is reported per batch of pages; uploading and waiting show as "Waiting for…".)
            # A fixed name: the document's title may name a patient.
            upload = self._json(requests.post(f"{API}/files/upload", headers=headers, timeout=120,
                                              json={"filename": "document.pdf", "content_type": "application/pdf"}))
            file_id = upload["file_id"]
            sent = requests.put(upload["upload_url"], data=_Body(pdf), timeout=900,
                                headers={"Content-Type": "application/pdf"})
            if not sent.ok:
                raise OcrError(f"The upload to Datalab failed (HTTP {sent.status_code})")
            self._json(requests.get(f"{API}/files/{file_id}/confirm", headers=headers, timeout=120))
            for start in range(0, len(pages), PAGES_PER_REQUEST):
                batch = pages[start:start + PAGES_PER_REQUEST]
                words = self._convert(upload["reference"], batch, headers)
                for page in batch:
                    yield page, words.get(page)
        except requests.RequestException as exc:
            raise OcrError(f"Could not reach Datalab ({type(exc).__name__})") from exc
        except (KeyError, ValueError, IndexError, TypeError) as exc:
            raise OcrError("Datalab's answer was not in the expected form") from exc
        finally:
            if file_id is not None:
                self._delete(f"files/{file_id}", headers)

    def _convert(self, reference: str, pages: list[int], headers: dict) -> dict:
        fields = {"file_url": reference, "page_range": ",".join(map(str, pages)), "output_format": "html,json",
                  "mode": MODE, "word_bboxes": "true", "paginate": "true", "disable_image_extraction": "true"}
        sent = self._json(requests.post(f"{API}/convert", headers=headers, timeout=600,
                                        files={k: (None, v) for k, v in fields.items()}))
        request_id, check_url = sent["request_id"], sent["request_check_url"]
        if not check_url.startswith(API):
            raise OcrError("Datalab gave an unexpected address for the result")
        try:
            return words_by_page(self._wait(check_url, headers))
        finally:
            self._delete(f"results/{request_id}", headers)  # otherwise Datalab keeps the result for about a day

    def _wait(self, check_url: str, headers: dict) -> dict:
        deadline = time.monotonic() + TIMEOUT_S
        while time.monotonic() < deadline:
            time.sleep(5)
            answer = requests.get(check_url, headers=headers, timeout=120)
            if answer.status_code == 429:
                time.sleep(60)
                continue
            result = self._json(answer)
            if result.get("status") == "processing":
                continue
            if not result.get("success"):
                raise OcrError(f"Datalab could not read the document: {result.get('error') or 'no reason given'}")
            if not result.get("html") and result.get("result_url"):  # too big to be sent inline
                result = self._json(requests.get(result["result_url"], timeout=600))
            return result
        raise OcrError("Datalab did not finish in time")

    @staticmethod
    def _json(answer) -> dict:
        if not answer.ok:
            raise OcrError(f"Datalab refused the request (HTTP {answer.status_code})")
        return answer.json()

    @staticmethod
    def _delete(path: str, headers: dict) -> None:
        try:
            requests.delete(f"{API}/{path}", headers=headers, timeout=60).raise_for_status()
        except requests.RequestException:
            log.warning("Could not delete %s from Datalab", path, exc_info=True)
