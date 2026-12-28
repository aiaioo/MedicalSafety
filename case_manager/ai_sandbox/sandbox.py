"""Runs one Python script that Claude wrote, for the AI workspace. Never run by the web app itself: systemd starts it
for each connection (deploy/case-ai-sandbox@.service) as a throwaway user with no network, no sight of the app's files
or data, little memory, no swap and a time limit. The request (stdin) holds the script and the page texts it may work
on; the reply (stdout) is what it printed. Nothing is written anywhere. Standard library only."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import traceback

MAX_REQUEST = 20 * 1024 * 1024
MAX_OUTPUT = 30_000


class _Capped(io.StringIO):
    def write(self, text):
        if self.tell() < MAX_OUTPUT:
            super().write(text[:MAX_OUTPUT - self.tell()])
        return len(text)


def main() -> None:
    request = json.loads(sys.stdin.buffer.readline(MAX_REQUEST))
    out = _Capped()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            # pages: {doc_id: [text of page 1, ...]}; titles: {doc_id: title}
            exec(compile(request["code"], "script", "exec"),
                 {"__name__": "__main__", "pages": request.get("pages", {}), "titles": request.get("titles", {})})
        except SystemExit:
            pass
        except BaseException:
            print(traceback.format_exc(limit=-3))
    sys.__stdout__.write(json.dumps({"output": out.getvalue()}) + "\n")


if __name__ == "__main__":
    main()
