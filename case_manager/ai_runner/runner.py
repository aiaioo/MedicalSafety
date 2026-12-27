"""The only thing on the server that starts Claude Code for the AI workspace. It runs as its own unprivileged user
(case-ai), which holds the Claude sign-in and can read none of the app's files.

The web app connects to a Unix socket and sends one line of JSON: {"prompt", "system", "model", "user_key",
"mcp_url", "mcp_token"}. The reply is Claude Code's stream-json output, a line at a time, then
{"type": "runner_exit", "code": ..., "stderr": ...}. Closing the connection stops the run. One run at a time.

The command line is fixed here: the caller cannot give Claude any tool but the ones the web app serves over MCP, and
web search. It has nothing that reads or writes files, runs commands or opens a web address.
Standard library only.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import signal
import socket
import struct
import subprocess
import tempfile
import threading

SOCKET = os.environ.get("CASE_AI_SOCKET", "/run/case-ai/runner.sock")
CLAUDE = os.environ.get("CASE_AI_CLAUDE", "/opt/case-ai/claude")
WORK = os.environ.get("CASE_AI_WORK", "/var/lib/case-ai/work")
CLIENT_USER = os.environ.get("CASE_AI_CLIENT_USER", "case-manager")  # whose connections are answered
MAX_SECONDS = 45 * 60
MCP_URL_RE = re.compile(r"^http://127\.0\.0\.1:\d+/[A-Za-z0-9/_-]+$")

_busy = threading.Lock()


def command(job: dict, mcp_config: str) -> list[str]:
    return [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--model", job["model"],
            "--tools", "WebSearch", "--strict-mcp-config", "--mcp-config", mcp_config,
            "--allowedTools", "mcp__case", "WebSearch",
            "--permission-mode", "dontAsk", "--setting-sources", "", "--no-session-persistence",
            "--disable-slash-commands", "--system-prompt", job["system"]]


def environment() -> dict:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "CLAUDE_CONFIG_DIR", "LANG") if k in os.environ}
    env.update(DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1",
               CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", ENABLE_TOOL_SEARCH="false", MAX_MCP_OUTPUT_TOKENS="60000")
    return env


def run(conn: socket.socket, job: dict) -> None:
    if job["model"] not in ("sonnet", "opus") or not MCP_URL_RE.match(job["mcp_url"]):
        raise ValueError("bad request")
    folder = os.path.join(WORK, re.sub(r"[^a-z0-9]", "", job["user_key"])[:40] or "none")  # one for each user
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, config = tempfile.mkstemp(prefix="mcp-", suffix=".json", dir=folder)  # a file, so `ps` doesn't show the token
    with os.fdopen(fd, "w") as f:
        json.dump({"mcpServers": {"case": {"type": "http", "url": job["mcp_url"],
                                           "headers": {"Authorization": "Bearer " + job["mcp_token"]}}}}, f)
    try:
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(command(job, config), cwd=folder, env=environment(), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=errors, start_new_session=True)

            def stop():
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            def watch():  # the client says nothing more, so anything read (the end, too) means stop
                try:
                    conn.recv(1)
                except OSError:
                    pass
                stop()

            timer = threading.Timer(MAX_SECONDS, stop)
            timer.start()
            threading.Thread(target=watch, daemon=True).start()
            try:
                proc.stdin.write(job["prompt"].encode("utf-8"))
                proc.stdin.close()
                for line in proc.stdout:
                    conn.sendall(line)
                code = proc.wait()
                errors.seek(0)
                said = errors.read()[-2000:].decode("utf-8", "replace")
                conn.sendall((json.dumps({"type": "runner_exit", "code": code, "stderr": said}) + "\n").encode())
            finally:
                timer.cancel()
                stop()
                proc.wait()
    finally:
        os.unlink(config)


def _peer_allowed(conn: socket.socket) -> bool:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1] == pwd.getpwnam(CLIENT_USER).pw_uid


def handle(conn: socket.socket) -> None:
    with conn:
        try:
            if not _peer_allowed(conn):
                return
            with conn.makefile("rb") as f:
                request = f.readline(2_000_000)
            if not _busy.acquire(blocking=False):
                conn.sendall(b'{"type": "runner_busy"}\n')
                return
            try:
                run(conn, json.loads(request))
            finally:
                _busy.release()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # the request holds case material: say what kind of failure, not what was in it
            print(f"run failed: {type(exc).__name__}", flush=True)
        finally:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def main() -> None:
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCKET)
    os.chmod(SOCKET, 0o666)  # who is connecting is checked instead, in _peer_allowed
    server.listen(4)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
