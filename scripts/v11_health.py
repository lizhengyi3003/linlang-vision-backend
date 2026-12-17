"""Local, anonymous probes and systemd controls for the v11 user service only."""

import http.client
import os
from pathlib import Path
import subprocess
import time

from scripts.verify_release import VerificationError, require, strict_json

UNIT = "class-vision-v11.service"
HTTP = 18000
WS = 8001


def get(port, path, status):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        with conn.getresponse() as response:
            body = response.read(256 * 1024 + 1)
            require(response.status == status and len(body) <= 256 * 1024, "probe_response")
            return response.headers, body
    finally:
        conn.close()


def probe(expected):
    health = strict_json(get(HTTP, "/api/health", 200)[1])
    require(health.get("status") == "ok" and health.get("release") == expected
            and health.get("ws_port") == WS, "health_version")
    require(get(HTTP, "/", 302)[0].get("Location") == "/login", "login_redirect")
    headers, page = get(HTTP, "/login", 200)
    require(headers.get_content_type() == "text/html" and all(item in page for item in (
        b'id="loginForm"', b'id="username"', b'id="password"', b"/api/auth/login",
    )), "login_page")
    config = strict_json(get(HTTP, "/api/system/config", 200)[1])
    require(config.get("system_name") and config["system_name"] == health.get("system_name"), "system_config")
    require(strict_json(get(HTTP, "/api/auth/me", 401)[1]).get("detail"), "anonymous_auth")
    # Production Tornado rejects missing Origin before any websocket session is opened.
    get(WS, "/ws/office", 403)


def systemctl(*args):
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", *args, UNIT], check=True, timeout=45,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        env={key: os.environ[key] for key in ("HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
             if key in os.environ},
    )
    return result.stdout


class Service:
    def __init__(self, root):
        self.root = root

    def restart(self, *, rollback):
        if rollback:
            # A bad version may have exhausted the unit's StartLimitBurst.
            systemctl("reset-failed")
        systemctl("restart")

    def running(self, expected):
        fields = systemctl("show", "--property=LoadState,ActiveState,MainPID,WorkingDirectory,NeedDaemonReload")
        unit = dict(line.split("=", 1) for line in fields.splitlines())
        pid = int(unit["MainPID"])
        require(unit["LoadState"] == "loaded" and unit["ActiveState"] == "active"
                and unit["NeedDaemonReload"] == "no" and pid > 0
                and unit["WorkingDirectory"] == str(self.root / "current")
                and Path(f"/proc/{pid}/cwd").readlink() == self.root / "releases" / expected,
                "unit_mismatch")
        return pid

    def check(self, expected):
        pid = self.running(expected)
        probe(expected)
        require(self.running(expected) == pid, "unstable_service")

    def wait(self, expected):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                self.check(expected)
            except (OSError, http.client.HTTPException, ValueError, KeyError, subprocess.SubprocessError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(2, remaining))
            else:
                # Calls have their own timeouts. A late success cannot commit a release.
                if time.monotonic() < deadline:
                    return
                break
        raise VerificationError("readiness_timeout")
