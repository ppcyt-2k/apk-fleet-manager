#!/usr/bin/env python3
"""Zero-dependency Admin PIN-protected LAN Download Portal."""

import hmac
import json
import os
import secrets
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
INDEX_PATH = BASE_DIR / "index.html"

SESSION_TTL_SEC = 12 * 60 * 60
RATE_WINDOW_SEC = 60
RATE_MAX_FAILS = 5

raw_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
HOST = os.environ.get("HOST") or str(raw_cfg.get("host", "0.0.0.0"))
PORT = int(os.environ.get("PORT") or raw_cfg.get("port", 8080))
ADMIN_CODE = str(os.environ.get("ADMIN_CODE") or raw_cfg.get("admin_code", ""))
TITLE = str(raw_cfg.get("title", "Cổng Tải Admin"))
DISPLAY_IP = str(raw_cfg.get("display_ip", ""))
DOWNLOADS_DIR = (BASE_DIR / str(raw_cfg.get("downloads_dir", "./downloads"))).resolve()
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

if not ADMIN_CODE:
    raise SystemExit("ERROR: admin_code is empty in config.json")

LOCK = threading.Lock()
SESSIONS: Dict[str, float] = {}
FAILS: Dict[str, Dict[str, float]] = {}


def get_valid_session(headers: Any) -> Optional[str]:
    raw_cookie = headers.get("Cookie")
    if not raw_cookie:
        return None
    cookie = SimpleCookie()
    cookie.load(raw_cookie)
    morsel = cookie.get("adm_sid")
    if not morsel:
        return None
    sid = morsel.value
    with LOCK:
        exp = SESSIONS.get(sid)
        if not exp:
            return None
        if time.time() > exp:
            SESSIONS.pop(sid, None)
            return None
        return sid


def is_rate_limited(ip: str) -> bool:
    now = time.time()
    with LOCK:
        rec = FAILS.get(ip)
        if not rec:
            return False
        if now - rec["start"] > RATE_WINDOW_SEC:
            FAILS.pop(ip, None)
            return False
        return rec["count"] >= RATE_MAX_FAILS


def record_fail(ip: str) -> None:
    now = time.time()
    with LOCK:
        rec = FAILS.get(ip)
        if not rec or now - rec["start"] > RATE_WINDOW_SEC:
            FAILS[ip] = {"count": 1, "start": now}
        else:
            rec["count"] += 1


def resolve_download_path(raw_segment: str) -> Optional[Path]:
    decoded = urllib.parse.unquote(raw_segment)
    if not decoded or "\x00" in decoded or "/" in decoded or "\\" in decoded:
        return None
    if decoded in (".", "..") or ".." in decoded:
        return None
    candidate = (DOWNLOADS_DIR / decoded).resolve()
    if candidate.parent != DOWNLOADS_DIR:
        return None
    return candidate


class PortalHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: Any, cookie_hdr: Optional[str] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie_hdr:
            self.send_header("Set-Cookie", cookie_hdr)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = INDEX_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/me":
            sid = get_valid_session(self.headers)
            self._send_json(200, {"unlocked": bool(sid), "title": TITLE, "display_ip": DISPLAY_IP})
            return

        if path == "/api/files":
            if not get_valid_session(self.headers):
                self._send_json(401, {"error": "Yêu cầu mã Admin."})
                return
            files = []
            for p in sorted(DOWNLOADS_DIR.iterdir(), key=lambda x: x.name.lower()):
                if p.is_file():
                    st = p.stat()
                    files.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime * 1000)})
            self._send_json(200, {"files": files})
            return

        if path.startswith("/download/"):
            if not get_valid_session(self.headers):
                self._send_json(401, {"error": "Yêu cầu mã Admin để tải file."})
                return
            seg = path[len("/download/"):]
            target = resolve_download_path(seg)
            if not target:
                self._send_json(400, {"error": "Tên file không hợp lệ."})
                return
            if not target.is_file():
                self._send_json(404, {"error": "Không tìm thấy file."})
                return

            total = target.stat().st_size
            disp = f"attachment; filename*=UTF-8''{urllib.parse.quote(target.name)}"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(total))
            self.send_header("Content-Disposition", disp)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with target.open("rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/unlock":
            ip = self.client_address[0]
            if is_rate_limited(ip):
                self._send_json(429, {"error": "Nhập sai quá nhiều lần. Vui lòng thử lại sau 1 phút."})
                return
            try:
                length = min(16384, int(self.headers.get("Content-Length", "0")))
                body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "Dữ liệu không hợp lệ."})
                return

            code = str(body.get("code", ""))
            if not hmac.compare_digest(code.encode("utf-8"), ADMIN_CODE.encode("utf-8")):
                record_fail(ip)
                self._send_json(403, {"error": "Sai mã Admin!"})
                return

            with LOCK:
                FAILS.pop(ip, None)
                sid = secrets.token_hex(32)
                SESSIONS[sid] = time.time() + SESSION_TTL_SEC
            self._send_json(200, {"ok": True}, f"adm_sid={sid}; HttpOnly; Path=/; SameSite=Lax")
            return

        if path == "/api/logout":
            sid = get_valid_session(self.headers)
            if sid:
                with LOCK:
                    SESSIONS.pop(sid, None)
            self._send_json(200, {"ok": True}, "adm_sid=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax")
            return

        self._send_json(404, {"error": "Not found"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), PortalHandler)
    print(f"Admin Download Portal listening on http://{HOST}:{PORT}")
    print(f"Downloads folder: {DOWNLOADS_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
