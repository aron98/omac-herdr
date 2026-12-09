"""herdr-bridge sidecar (SPEC §4.3). Runs on the host, one per `omac start`.

Self-contained on purpose: omac runs this from its registered snapshot of the
skill, so it cannot import the plugin package. Keep the validation rules in
sync with plugin/omac_herdr/core.py (tests/test_sidecar.py checks both).

Security (SPEC S4): requests come from the sandbox and are untrusted. We accept
only a session id, validate it, and build every herdr parameter ourselves:
the pane id, source, agent label, harness and resume command come from the
host environment, never from the request.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
from urllib.parse import parse_qsl, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import List, Optional

SOURCE = "custom:omac-herdr"
HARNESSES = {
    "claude-code": ("claude", r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    "opencode": ("opencode", r"ses_[A-Za-z0-9]{1,64}"),
}
MAX_BODY = 8192
AGENT_ID_RE = r"[a-z0-9]{10}"
# `omac-herdr start --model/--effort` for OpenCode (SPEC §4.1 step 5a, spike S7): the launcher
# validates them and passes them in OMAC_HERDR_MODEL / OMAC_HERDR_EFFORT (env_passthrough); we
# check them again and report them on GET /launch for the OpenCode plugin. Same rules as
# core.validate_model / core.validate_effort (tests/test_sidecar.py checks both).
MODEL_RE = r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}"
VARIANT_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}"
OPENCODE_EFFORT = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def log(message: str) -> None:
    print(f"[herdr-bridge] {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- validation
def valid_session_id(harness: str, session_id: object) -> bool:
    return (harness in HARNESSES and isinstance(session_id, str)
            and re.fullmatch(HARNESSES[harness][1], session_id) is not None)


def resume_argv_ok(argv: List[str]) -> bool:
    return (0 < len(argv) <= 64 and "/" not in argv[0]
            and not any("'" in a or _CONTROL.search(a) for a in argv)
            and sum(len(a.encode()) for a in argv) <= 8192)


def launcher(env) -> Optional[str]:
    """The omac-herdr launcher path, as set by the launcher itself on the host."""
    path = env.get("OMAC_HERDR_LAUNCHER", "")
    if (os.path.isabs(path) and path.endswith(os.path.join("plugin", "launch.py"))
            and os.path.isfile(path)):
        return path
    return None


def agent_id(env) -> Optional[str]:
    value = env.get("OMAC_HERDR_AGENT_ID", "")
    return value if re.fullmatch(AGENT_ID_RE, value) else None


def resume_argv(env, harness: str, session_id: str) -> Optional[List[str]]:
    path, workdir = launcher(env), env.get("OMAC_WORKDIR", "")
    if not path or not os.path.isabs(workdir) or not valid_session_id(harness, session_id):
        return None
    argv = ["python3", path, "resume", "--harness", harness, "--session", session_id, "--workdir", workdir]
    if agent_id(env):
        argv += ["--agent-id", agent_id(env)]       # a resumed helper agent stays a helper agent
    return argv if resume_argv_ok(argv) else None


def opencode_model(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    base, hash_, variant = value.partition("#")
    provider, slash, model = base.partition("/")
    if (not re.fullmatch(MODEL_RE, base) or (hash_ and not re.fullmatch(VARIANT_RE, variant))
            or not slash or not model or model.startswith("/")):
        return None
    return value


def launch_options(env) -> dict:
    """GET /launch: the model and effort chosen at `omac-herdr start`, for the OpenCode plugin.
    Only for OpenCode (Claude Code gets them on its command line); a value that doesn't validate
    is reported as null, so the plugin keeps OpenCode's own default."""
    out = {"model": None, "effort": None}
    if env.get("OMAC_HERDR_HARNESS") != "opencode":
        return out
    out["model"] = opencode_model(env.get("OMAC_HERDR_MODEL"))
    effort = env.get("OMAC_HERDR_EFFORT")
    if effort in OPENCODE_EFFORT and out["model"] and "#" not in out["model"]:
        out["effort"] = effort
    return out


def harness_for(env, body: dict) -> Optional[str]:
    """Trusted host value first. Only when omac was started without the launcher
    do we accept the harness from the request, and then only a known name."""
    trusted = env.get("OMAC_HERDR_HARNESS")
    if trusted:
        return trusted if trusted in HARNESSES else None
    claimed = body.get("harness")
    return claimed if claimed in HARNESSES else None


def core_record(env, body: dict) -> "tuple[int, dict, Optional[dict]]":
    """Herdr Core mode: validate and return the record to store. No core calls at all:
    status comes from the agent's own OSC 7501 output, and resume is offered by the mod."""
    terminal = env.get("HC_TERMINAL_ID", "")
    harness = harness_for(env, body)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", terminal):
        return 204, {}, None
    if harness is None:
        return 400, {"error": "unknown harness"}, None
    session_id = body.get("session_id")
    if not valid_session_id(harness, session_id):
        return 400, {"error": f"invalid {harness} session id"}, None
    workdir = env.get("OMAC_WORKDIR", "")
    if not os.path.isabs(workdir):
        return 204, {}, None
    record = {"harness": harness, "session_id": session_id, "workdir": workdir, "terminal": terminal}
    if agent_id(env):
        record["agent_id"] = agent_id(env)
    return 202, {"stored": True}, record


def store_core_record(env, record: dict) -> bool:
    import time
    state = env.get("OMAC_HERDR_STATE_DIR", "")
    if not os.path.isabs(state):
        return False
    try:
        folder = os.path.join(state, "sessions")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        path = os.path.join(folder, f"core-{record['terminal']}.json")
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({**record, "updated": time.time()}, fh)
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log(f"could not store session: {exc}")
        return False


def session_report(env, body: dict) -> "tuple[int, dict, Optional[dict]]":
    """Return (status, response, herdr params or None). Pure, for testing."""
    if not env.get("HERDR_SOCKET_PATH") or not env.get("HERDR_PANE_ID"):
        return 204, {}, None
    harness = harness_for(env, body)
    if harness is None:
        return 400, {"error": "unknown harness"}, None
    session_id = body.get("session_id")
    if not valid_session_id(harness, session_id):
        return 400, {"error": f"invalid {harness} session id"}, None
    params = {"pane_id": env["HERDR_PANE_ID"], "source": SOURCE, "agent": HARNESSES[harness][0],
              "agent_session_id": session_id}
    argv = resume_argv(env, harness, session_id)
    if argv:
        params["resume_argv"] = argv
    return 200, {"reported": True, "resume": bool(argv)}, params


# ---------------------------------------------------------------- herdr
def herdr_call(socket_path: str, method: str, params: dict) -> dict:
    request = {"id": f"herdr-bridge-{os.getpid()}", "method": method, "params": params}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(socket_path)
        sock.sendall((json.dumps(request) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    response = json.loads(buf.decode() or "{}")
    if "error" in response:
        raise RuntimeError(response["error"])
    return response.get("result") or {}


RETRYABLE = {"resume_not_accepted", "agent_not_detected", "pane_not_found"}


def remember(terminal: Optional[str], params: dict) -> None:
    """Store the last report for the omac-herdr relay, which re-sends it after a
    decision (herdr forgets resume commands when a pane's blocked state is released)."""
    state = os.environ.get("OMAC_HERDR_STATE_DIR", "")
    if not terminal or not os.path.isabs(state) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", terminal):
        return
    try:
        folder = os.path.join(state, "sessions")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        tmp = os.path.join(folder, f".{terminal}.tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({k: v for k, v in params.items() if k != "pane_id"}, fh)
        os.replace(tmp, os.path.join(folder, f"{terminal}.json"))
    except OSError as exc:
        log(f"could not store session: {exc}")


class PaneGone(Exception):
    pass


def current_pane(call, terminal: Optional[str], fallback: str) -> str:
    """Pane ids change when a pane moves; the terminal id recorded by the launcher
    does not. Resolve it before every report so we never write to another pane."""
    if not terminal:
        return fallback
    for pane in call("pane.list", {}).get("panes", []):
        if pane.get("terminal_id") == terminal:
            return pane["pane_id"]
    raise PaneGone(terminal)


def report_with_retry(call, params: dict, attempts: int = 30, delay: float = 1.0, sleep=None,
                      terminal: Optional[str] = None) -> bool:
    """herdr accepts a resume_argv only once it has detected the agent in the pane,
    and Claude's SessionStart hook fires before that. Retry instead of taking the
    pane's lifecycle authority (which would switch off herdr's own detection)."""
    import time
    sleep = sleep or time.sleep
    for attempt in range(attempts):
        try:
            pane = current_pane(call, terminal, params["pane_id"])
            call("pane.report_agent_session", {**params, "pane_id": pane})
            log(f"reported session {params.get('agent_session_id')} for pane {pane} "
                f"(resume={'resume_argv' in params})")
            remember(terminal, params)
            return True
        except PaneGone:
            log("pane is gone; not reporting")
            return False
        except RuntimeError as exc:
            code = exc.args[0].get("code") if exc.args and isinstance(exc.args[0], dict) else ""
            if code not in RETRYABLE or attempt == attempts - 1:
                log(f"herdr report failed: {exc}")
                return False
        except (OSError, ValueError) as exc:
            log(f"herdr report failed: {exc}")
            return False
        sleep(delay)
    return False


# ---------------------------------------------------------------- orchestration
ORCHESTRATION = re.compile(r"/(agents|inbox)(/[a-z0-9]{10}/(prompt|read|wait|stop))?")


def orchestrate(env, method: str, path: str, query: dict, body: dict) -> "tuple[int, dict]":
    """Hand a validated route to the plugin's orchestrator (outside the sandbox, SPEC §4.6). Only
    the route, simple query values and the JSON body are passed; who is asking comes from our own
    host environment (OMAC_HERDR_AGENT_ID), never from the request."""
    root = launcher(env)
    if not root or not agent_id(env):
        return 409, {"error": "this agent was not started by omac-herdr; orchestration is not available"}
    script = os.path.join(os.path.dirname(root), "orchestrate.py")
    request = json.dumps({"method": method, "path": path, "query": query, "body": body})
    try:
        out = subprocess.run([sys.executable, script, "request"], input=request, capture_output=True,
                             text=True, timeout=28, env=dict(env))
        result = json.loads(out.stdout or "{}")
        status, response = int(result["status"]), result["body"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        log(f"orchestrator failed: {exc}")
        return 502, {"error": "orchestrator failed"}
    return status, response if isinstance(response, dict) else {}


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "herdr-bridge"
    last_reported: Optional[str] = None
    lock = threading.Lock()

    def log_message(self, fmt, *args):  # keep omac's sidecar log readable
        log(fmt % args)

    def reply(self, status: int, body: dict) -> None:
        data = b"" if status == 204 else json.dumps(body).encode()
        self.send_response(status)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/status":
            return self.reply(200, {"ok": True, "herdr": bool(os.environ.get("HERDR_SOCKET_PATH")),
                                    "agent": agent_id(os.environ)})
        if url.path == "/launch":
            return self.reply(200, launch_options(os.environ))
        if ORCHESTRATION.fullmatch(url.path):
            query = {k: v for k, v in parse_qsl(url.query)[:8] if k == "lines" and v.isdigit()}
            return self.reply(*orchestrate(os.environ, "GET", url.path, query, {}))
        return self.reply(404, {"error": "not found"})

    def read_body(self, required: bool) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.reply(400, {"error": "bad length"})
            return None
        if length == 0 and not required:
            return {}
        if not 0 < length <= MAX_BODY:
            self.reply(400, {"error": "body required (max 8 KiB)"})
            return None
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            self.reply(400, {"error": "invalid JSON"})
            return None
        if not isinstance(body, dict):
            self.reply(400, {"error": "expected a JSON object"})
            return None
        return body

    def do_POST(self):
        url = urlsplit(self.path)
        if ORCHESTRATION.fullmatch(url.path):
            body = self.read_body(required=False)
            if body is not None:
                self.reply(*orchestrate(os.environ, "POST", url.path, {}, body))
            return
        if url.path != "/session":
            return self.reply(404, {"error": "not found"})
        body = self.read_body(required=True)
        if body is None:
            return
        if os.environ.get("OMAC_HERDR_FRONTEND") == "core":
            status, response, record = core_record(os.environ, body)
            if record is not None and not store_core_record(os.environ, record):
                status, response = 500, {"error": "could not store"}
            return self.reply(status, response)
        status, response, params = session_report(os.environ, body)
        if params is not None:
            with Handler.lock:
                fresh = Handler.last_reported != params["agent_session_id"]
                Handler.last_reported = params["agent_session_id"]
            if fresh:
                threading.Thread(target=self.report, args=(params,), daemon=True).start()
            status, response = 202, {**response, "reported": "pending"}
        self.reply(status, response)

    @staticmethod
    def report(params: dict) -> None:
        call = lambda method, p: herdr_call(os.environ["HERDR_SOCKET_PATH"], method, p)  # noqa: E731
        if not report_with_retry(call, params, terminal=os.environ.get("OMAC_HERDR_TERMINAL")):
            with Handler.lock:
                if Handler.last_reported == params["agent_session_id"]:
                    Handler.last_reported = None        # let the next hook try again


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Skip HTTPServer's reverse-DNS lookup (stalls ~35 s on macOS).
        socket.socket.bind(self.socket, self.server_address)
        self.server_name, self.server_port = self.server_address[:2]


def main() -> int:
    port = int(os.environ["SIDECAR_PORT"])
    server = Server(("127.0.0.1", port), Handler)
    log(f"listening on 127.0.0.1:{port} (herdr pane: {os.environ.get('HERDR_PANE_ID') or 'none'})")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
