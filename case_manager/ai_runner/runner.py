"""The only thing on the server that starts Claude Code for the AI workspace. It runs as its own unprivileged user
(case-ai), which holds the Claude sign-in and can read none of the app's files.

The web app connects to a Unix socket and sends one line of JSON: {"prompt", "system", "model", "user_key",
"mcp_url", "mcp_token"}. The reply is Claude Code's stream-json output, a line at a time, then
{"type": "runner_exit", "code": ..., "stderr": ...}. Closing the connection stops the run. One run at a time.

The command line is fixed here: the caller cannot give Claude any tool but the ones the web app serves over MCP, and
web search. It has nothing that reads or writes files, runs commands or opens a web address.

For a full analysis ("keep": true) the connection stays open and the agents stay running, so that each keeps what it has
read: every further line is a turn {"agent", "system", "model", "prompt", "resume_prompt"}, answered with
{"type": "turn_start", "fresh"}, the stream-json lines and {"type": "turn_exit"}. A running agent gets "resume_prompt",
a new one "prompt". Their context is only ever in memory, and all of them end with the connection.
Standard library only.
"""

from __future__ import annotations

import json
import os
import pwd
import queue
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
MAX_SECONDS = 4 * 60 * 60  # of one session
# How long one call of a case tool may take. Without this Claude Code gives up after 60 seconds, though the app carries
# on, and calls again: that saved the same report three times.
TOOL_TIMEOUT_MS = 10 * 60 * 1000
MCP_URL_RE = re.compile(r"^http://127\.0\.0\.1:\d+/[A-Za-z0-9/_-]+$")

MAX_AGENTS = 3  # kept running at once; the one least lately used is ended to make room
_busy = threading.Lock()


def command(job: dict, mcp_config: str) -> list[str]:
    return [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--model", job["model"],
            "--tools", "WebSearch", "--strict-mcp-config", "--mcp-config", mcp_config,
            "--allowedTools", "mcp__case", "WebSearch",
            "--permission-mode", "dontAsk", "--thinking-display", "summarized", "--setting-sources", "", "--no-session-persistence",
            "--disable-slash-commands", "--system-prompt", job["system"]]


def environment() -> dict:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "CLAUDE_CONFIG_DIR", "LANG") if k in os.environ}
    env.update(DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1",
               CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", ENABLE_TOOL_SEARCH="false", MAX_MCP_OUTPUT_TOKENS="60000")
    return env


def _prepare(job: dict) -> tuple[str, str]:
    """The user's working folder, and the file telling Claude Code where the case tools are."""
    if job["model"] not in ("sonnet", "opus") or not MCP_URL_RE.match(job["mcp_url"]):
        raise ValueError("bad request")
    folder = os.path.join(WORK, re.sub(r"[^a-z0-9]", "", job["user_key"])[:40] or "none")  # one for each user
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, config = tempfile.mkstemp(prefix="mcp-", suffix=".json", dir=folder)  # a file, so `ps` doesn't show the token
    with os.fdopen(fd, "w") as f:
        json.dump({"mcpServers": {"case": {"type": "http", "url": job["mcp_url"],
                                           "headers": {"Authorization": "Bearer " + job["mcp_token"]},
                                           "timeout": TOOL_TIMEOUT_MS}}}, f)
    return folder, config


def run(conn: socket.socket, job: dict) -> None:
    folder, config = _prepare(job)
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


class Agent:
    """One Claude Code process that is given a turn at a time."""

    def __init__(self, job: dict, turn: dict, folder: str, config: str):
        self.errors = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(command(turn, config) + ["--input-format", "stream-json"], cwd=folder,
                                     env=environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.errors, start_new_session=True)

    def stop(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()
        self.errors.close()

    def turn(self, text: str, send) -> bool:
        """Gives it `text` and passes on what it says until its result. False if it died first."""
        message = {"type": "user", "message": {"role": "user", "content": text}}
        timer = threading.Timer(MAX_SECONDS, lambda: os.killpg(self.proc.pid, signal.SIGKILL))
        timer.start()
        try:
            self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            for line in self.proc.stdout:
                send(line)
                try:
                    if json.loads(line).get("type") == "result":
                        return True
                except ValueError:
                    pass
            return False
        except BrokenPipeError:
            return False
        finally:
            timer.cancel()


def run_kept(conn: socket.socket, job: dict) -> None:
    folder, config = _prepare(job)
    agents: dict[str, Agent] = {}  # least lately used first
    turns: queue.Queue = queue.Queue()

    def listen():  # further turns; the end of the connection ends everything, mid-turn too
        try:
            with conn.makefile("rb") as f:
                while line := f.readline(2_000_000):
                    turns.put(json.loads(line))
        except (OSError, ValueError):
            pass
        for agent in list(agents.values()):
            try:
                os.killpg(agent.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        turns.put(None)

    def say(event: dict):
        conn.sendall((json.dumps(event) + "\n").encode())

    threading.Thread(target=listen, daemon=True).start()
    turn = job
    try:
        while turn is not None:
            if turn["model"] not in ("sonnet", "opus"):
                raise ValueError("bad request")
            name = str(turn["agent"])
            agent = agents.pop(name, None)
            if agent is not None and agent.proc.poll() is not None:
                agent.stop()
                agent = None
            fresh = agent is None or bool(turn.get("restart"))
            if fresh:
                if agent is not None:
                    agent.stop()
                while len(agents) >= MAX_AGENTS:
                    agents.pop(next(iter(agents))).stop()
                agent = Agent(job, turn, folder, config)
            agents[name] = agent
            say({"type": "turn_start", "fresh": fresh})
            if not agent.turn(turn["prompt"] if fresh else turn["resume_prompt"], conn.sendall):
                agent.errors.seek(0)
                say({"type": "runner_exit", "code": agent.proc.poll(),
                     "stderr": agent.errors.read()[-2000:].decode("utf-8", "replace")})
                break
            say({"type": "turn_exit"})
            turn = turns.get()
    finally:
        for agent in agents.values():
            agent.stop()
        os.unlink(config)


def _peer_allowed(conn: socket.socket) -> bool:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1] == pwd.getpwnam(CLIENT_USER).pw_uid


def handle(conn: socket.socket) -> None:
    with conn:
        try:
            if not _peer_allowed(conn):
                return
            with conn.makefile("rb") as f:  # a client sends nothing more until it has had an answer
                request = f.readline(2_000_000)
            if not _busy.acquire(blocking=False):
                conn.sendall(b'{"type": "runner_busy"}\n')
                return
            try:
                job = json.loads(request)
                (run_kept if job.get("keep") else run)(conn, job)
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
