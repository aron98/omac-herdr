"""Minimal client for herdr's newline-delimited JSON socket API.

We talk to the socket directly instead of shelling out to the herdr CLI: it is
faster, has no argv-quoting surface, and works around CLI bugs such as
`herdr pane release-agent --source` being rejected in 0.9.5.
"""
from __future__ import annotations

import itertools
import json
import os
import socket
from typing import Any, Dict, Optional

_ids = itertools.count(1)


class HerdrError(Exception):
    """herdr answered with an error object, or could not be reached."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def current_pane(herdr: "Herdr", terminal: Optional[str], fallback: Optional[str]) -> Optional[str]:
    """Pane ids change when a pane moves to another tab/workspace (verified), but its
    terminal id does not. Resolve the current pane id from the terminal id recorded at
    launch; None if that terminal is gone. Without a terminal id, use the fallback."""
    if not terminal:
        return fallback
    for pane in herdr.call("pane.list").get("panes", []):
        if pane.get("terminal_id") == terminal:
            return pane.get("pane_id")
    return None


class Herdr:
    def __init__(self, socket_path: Optional[str] = None, timeout: float = 5.0):
        path = socket_path or os.environ.get("HERDR_SOCKET_PATH")
        if not path:
            raise HerdrError("no_socket", "HERDR_SOCKET_PATH is not set (not running inside herdr?)")
        self.socket_path = path
        self.timeout = timeout

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        request = {"id": f"omac-herdr-{os.getpid()}-{next(_ids)}", "method": method, "params": params or {}}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(self.socket_path)
                sock.sendall((json.dumps(request) + "\n").encode())
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
        except OSError as exc:
            raise HerdrError("unreachable", str(exc)) from exc
        try:
            response = json.loads(buf.decode() or "{}")
        except ValueError as exc:
            raise HerdrError("bad_response", buf[:200].decode(errors="replace")) from exc
        if "error" in response:
            err = response["error"] or {}
            raise HerdrError(str(err.get("code", "error")), str(err.get("message", "")))
        return response.get("result") or {}
