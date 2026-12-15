#!/usr/bin/env python3
"""Local HTTP API and Web UI server for APK Fleet Manager."""

import concurrent.futures
from collections import deque
import hashlib
import json
import os
import queue
import random
import re
import shlex
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
BRANCHES_PATH = BASE_DIR / "branches.data"
UI_PATH = BASE_DIR / "openUI.html"
CACHE_DIR = BASE_DIR / "cache"

BRANCH_RE = re.compile(r"^[A-Za-z0-9._-]+$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PKG_RE = re.compile(r"^[a-zA-Z0-9._]+$")
MAX_LOGS = 200
DEFAULT_TIMEOUT = 20
DEFAULT_DOWNLOAD_THREADS = 3
GOOGLE_PLAY_PKGS = ("com.google.android.gms", "com.android.vending")


def natural_sort_key(text: str) -> List[Any]:
    """Sort strings naturally so 2.apk precedes 10.apk."""
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def is_ignored_apk_name(name: str) -> bool:
    """Ignore hidden/temp APK artifacts (e.g. .unsigned_*.apk, .aligned_*.apk, ._*.apk)."""
    leaf = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return (not leaf) or leaf.startswith(".")


def load_json_file(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    """Load JSON object from file or return default if missing."""
    if not path.exists():
        return dict(default)
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json_file(path: Path, data: Dict[str, Any]) -> None:
    """Atomically write JSON object to disk."""
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp_path.replace(path)


def parse_branches_text(text: str) -> List[Dict[str, str]]:
    """Parse lines of 'branch_id=Display Label' into branch dicts."""
    branches: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            branch_id, label = line.split("=", 1)
            branch_id = branch_id.strip()
            label = label.strip() or branch_id
        else:
            branch_id = line
            label = line
        if not BRANCH_RE.match(branch_id) or branch_id in seen:
            continue
        seen.add(branch_id)
        branches.append({"id": branch_id, "label": label})
    return branches


def parse_checksums_text(text: str) -> Dict[str, str]:
    """Parse sha256sum-style lines '<sha256>  <filename>'."""
    result: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].lower(), parts[1].strip().lstrip("*")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            result[fname] = digest
    return result


def compute_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def compute_crc32(path: Path) -> int:
    """Compute unsigned 32-bit CRC-32 of a file."""
    crc = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> List[str]:
    """Extract ZIP archive while preventing ZipSlip path traversal."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = os.path.realpath(str(dest_dir))
    extracted: List[str] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_name = member.filename.replace("\\", "/")
            if not member_name or member_name.endswith("/"):
                continue
            target_path = os.path.realpath(os.path.join(dest_real, member_name))
            if os.path.commonpath([dest_real, target_path]) != dest_real:
                raise ValueError(f"Unsafe ZIP entry path blocked: {member.filename}")
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(member, "r") as src, open(target_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(member_name)

    return extracted


def _calc_rolling_speed(samples: deque, now: float, start_t: float, window_sec: float = 3.0) -> float:
    """Compute recent transfer speed in MB/s over a sliding time window."""
    cutoff = now - window_sec
    while samples and samples[0][0] < cutoff:
        samples.popleft()
    if not samples:
        return 0.0
    window_bytes = sum(item[1] for item in samples)
    span = max(0.25, min(window_sec, now - samples[0][0]) if len(samples) > 1 else (now - start_t))
    return (window_bytes / (1024 * 1024)) / span


class RangeUnsupportedError(Exception):
    """Raised when the remote server does not support HTTP Range requests."""


class _SlowStreamError(Exception):
    """Raised when a chunk stream is too slow or stalled and should be reset."""


_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _append_query_param(url: str, key: str, value: str) -> str:
    """Append or replace a single query parameter on a URL cleanly."""
    parts = urllib.parse.urlsplit(url)
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != key]
    pairs.append((key, value))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(pairs), parts.fragment))


def _open_range(url: str, start: int, end: int, timeout: int):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "apk-fleet-manager/1.2",
            "Accept-Encoding": "identity",
            "Range": f"bytes={start}-{end}",
        },
    )
    return urllib.request.urlopen(req, timeout=timeout)


def _resolve_range_target(url: str, timeout: int = 20, max_attempts: int = 3) -> Tuple[str, int]:
    last_err: Optional[Exception] = None
    for attempt in range(max_attempts):
        try:
            with _open_range(url, 0, 0, timeout) as resp:
                code = resp.getcode()
                if code == 200:
                    raise RangeUnsupportedError("Server returned HTTP 200 instead of 206")
                if code != 206:
                    raise RuntimeError(f"HTTP {code} probing remote ZIP")
                cr = resp.headers.get("Content-Range", "")
                m = _CONTENT_RANGE_RE.search(cr)
                if not m:
                    raise RangeUnsupportedError(f"Missing Content-Range header: {cr}")
                resp.read(1)
                return resp.geturl(), int(m.group(1))
        except RangeUnsupportedError:
            raise
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            if code == 200:
                raise RangeUnsupportedError("HTTP 200")
            last_err = err
            if code not in (429, 500, 502, 503, 504) or attempt >= max_attempts - 1:
                raise
        except Exception as exc:
            last_err = exc
            if attempt >= max_attempts - 1:
                raise
        time.sleep(min(3.0, 0.4 * (attempt + 1)) + random.uniform(0.1, 0.6))
    raise last_err or RuntimeError("Failed probing remote ZIP")


_CONTENT_RANGE_SPAN_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


def _verify_content_range(headers, expected_start: int, expected_end: int) -> None:
    cr = headers.get("Content-Range", "")
    m = _CONTENT_RANGE_SPAN_RE.search(cr)
    if not m:
        raise RuntimeError(f"Missing Content-Range header in HTTP 206 response: {cr!r}")
    s1 = int(m.group(1))
    s2 = int(m.group(2))
    if s1 != expected_start or s2 < expected_start:
        raise RuntimeError(f"Content-Range mismatch: requested {expected_start}-{expected_end}, got {s1}-{s2}")


def _fetch_range_bytes(resolved_url: str, start: int, end: int, timeout: int = 25, max_attempts: int = 3) -> bytes:
    expected = end - start + 1
    last_err: Optional[Exception] = None
    for attempt in range(max_attempts):
        try:
            with _open_range(resolved_url, start, end, timeout) as resp:
                if resp.getcode() == 200:
                    raise RangeUnsupportedError("Server returned HTTP 200 for Range request")
                if resp.getcode() != 206:
                    raise RuntimeError(f"HTTP {resp.getcode()} reading Range {start}-{end}")
                _verify_content_range(resp.headers, start, end)
                data = resp.read()
            if len(data) != expected:
                raise EOFError(f"Short Range read: expected {expected}, got {len(data)}")
            return data
        except RangeUnsupportedError:
            raise
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            last_err = err
            if code not in (429, 500, 502, 503, 504) or attempt >= max_attempts - 1:
                raise
        except Exception as exc:
            last_err = exc
            if attempt >= max_attempts - 1:
                raise
        time.sleep(min(2.5, 0.3 * (attempt + 1)) + random.uniform(0.1, 0.5))
    raise last_err or RuntimeError("Failed reading Range bytes")


def fetch_remote_zip_index(zip_url: str, timeout: int = 15) -> Dict[str, Any]:
    resolved_url, total_size = _resolve_range_target(zip_url, timeout)
    if total_size < 22:
        raise RuntimeError(f"Remote file too small to be ZIP ({total_size} bytes)")

    tail_start = max(0, total_size - 65557)
    tail = _fetch_range_bytes(resolved_url, tail_start, total_size - 1, timeout)

    eocd_pos = -1
    for i in range(len(tail) - 22, -1, -1):
        if tail[i:i + 4] == b"PK\x05\x06":
            comment_len = struct.unpack_from("<H", tail, i + 20)[0]
            if i + 22 + comment_len <= len(tail):
                eocd_pos = i
                break
    if eocd_pos < 0:
        raise RuntimeError("ZIP EOCD not found")

    _, _, entries_disk, total_entries, cd_size, cd_offset = struct.unpack_from("<HHHHII", tail, eocd_pos + 4)
    if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF or entries_disk == 0xFFFF or total_entries == 0xFFFF:
        loc_pos = eocd_pos - 20
        if loc_pos < 0 or tail[loc_pos:loc_pos + 4] != b"PK\x06\x07":
            raise RuntimeError("ZIP64 EOCD Locator not found")
        zip64_offset = struct.unpack_from("<Q", tail, loc_pos + 8)[0]
        z64 = _fetch_range_bytes(resolved_url, zip64_offset, zip64_offset + 55, timeout)
        if len(z64) < 56 or z64[:4] != b"PK\x06\x06":
            raise RuntimeError("Invalid ZIP64 EOCD")
        cd_size, cd_offset = struct.unpack_from("<QQ", z64, 40)

    if cd_offset + cd_size > total_size or cd_size > 64 * 1024 * 1024:
        raise RuntimeError("Invalid ZIP Central Directory bounds")

    if cd_offset >= tail_start and (cd_offset - tail_start) + cd_size <= len(tail):
        rel = cd_offset - tail_start
        cd_bytes = tail[rel:rel + cd_size]
    else:
        cd_bytes = _fetch_range_bytes(resolved_url, cd_offset, cd_offset + cd_size - 1, timeout)

    entries: Dict[str, Dict[str, Any]] = {}
    pos = 0
    while pos + 46 <= len(cd_bytes):
        if cd_bytes[pos:pos + 4] != b"PK\x01\x02":
            raise RuntimeError(f"Corrupt Central Directory at {pos}")
        _, _, _, method, _, _, crc32_val, comp_size, uncomp_size, name_len, extra_len, comment_len, _, _, _, lh_offset = struct.unpack_from(
            "<HHHHHHIIIHHHHHII", cd_bytes, pos + 4
        )
        name_start = pos + 46
        extra_start = name_start + name_len
        next_pos = extra_start + extra_len + comment_len
        name = cd_bytes[name_start:extra_start].decode("utf-8", errors="replace").replace("\\", "/")

        if extra_len >= 4 and (comp_size == 0xFFFFFFFF or uncomp_size == 0xFFFFFFFF or lh_offset == 0xFFFFFFFF):
            ep = extra_start
            extra_end = extra_start + extra_len
            while ep + 4 <= extra_end:
                hid, fsize = struct.unpack_from("<HH", cd_bytes, ep)
                dp = ep + 4
                if hid == 0x0001 and dp + fsize <= extra_end:
                    fp = dp
                    if uncomp_size == 0xFFFFFFFF and fp + 8 <= dp + fsize:
                        uncomp_size = struct.unpack_from("<Q", cd_bytes, fp)[0]
                        fp += 8
                    if comp_size == 0xFFFFFFFF and fp + 8 <= dp + fsize:
                        comp_size = struct.unpack_from("<Q", cd_bytes, fp)[0]
                        fp += 8
                    if lh_offset == 0xFFFFFFFF and fp + 8 <= dp + fsize:
                        lh_offset = struct.unpack_from("<Q", cd_bytes, fp)[0]
                    break
                ep = dp + fsize

        if name and not name.endswith("/"):
            entries[name] = {
                "offset": lh_offset,
                "comp_size": comp_size,
                "uncomp_size": uncomp_size,
                "method": method,
                "crc32": crc32_val,
            }
        pos = next_pos

    manifest_json = None
    m_entry = entries.get("manifest.json")
    if m_entry is None:
        sub_manifests = [
            k for k in entries.keys()
            if k.endswith("/manifest.json") and not k.startswith("__MACOSX/") and k.count("/") == 1
        ]
        if len(sub_manifests) == 1:
            m_entry = entries.get(sub_manifests[0])
    if m_entry and m_entry["comp_size"] <= 4 * 1024 * 1024:
        m_off = m_entry["offset"]
        m_comp = m_entry["comp_size"]
        fetch_end = min(total_size - 1, m_off + 30 + 512 + m_comp)
        window = _fetch_range_bytes(resolved_url, m_off, fetch_end, timeout)
        if len(window) >= 30 and window[:4] == b"PK\x03\x04":
            lh_nlen, lh_elen = struct.unpack_from("<HH", window, 26)
            d_rel = 30 + lh_nlen + lh_elen
            if d_rel + m_comp <= len(window):
                raw = window[d_rel:d_rel + m_comp]
            else:
                raw = _fetch_range_bytes(resolved_url, m_off + d_rel, m_off + d_rel + m_comp - 1, timeout)
            if m_entry["method"] == 0:
                manifest_json = raw.decode("utf-8", errors="replace")
            elif m_entry["method"] == 8:
                manifest_json = zlib.decompress(raw, -zlib.MAX_WBITS).decode("utf-8", errors="replace")

    return {
        "zip_url": zip_url,
        "total_size": total_size,
        "entries": entries,
        "manifest_json": manifest_json,
    }


def extract_apk_package_name(apk_path: Path) -> str:
    """Extract package name from binary AndroidManifest.xml inside an APK."""
    try:
        with zipfile.ZipFile(apk_path, "r") as zf:
            data = zf.read("AndroidManifest.xml")
        if len(data) < 16:
            return ""
        rtype, hdr_size, file_size = struct.unpack_from("<HHI", data, 0)
        if rtype != 0x0003:
            return ""
        pos = hdr_size
        strings: List[str] = []
        while pos + 8 <= len(data):
            ctype, chdr_size, csize = struct.unpack_from("<HHI", data, pos)
            if csize < 8 or pos + csize > len(data):
                break
            if ctype == 0x0001 and pos + 28 <= len(data):
                scount, _, flags, sstart, _ = struct.unpack_from("<IIIII", data, pos + 8)
                is_utf8 = (flags & 0x100) != 0
                offsets_base = pos + chdr_size
                pool_base = pos + sstart
                for i in range(scount):
                    off = struct.unpack_from("<I", data, offsets_base + i * 4)[0]
                    sp = pool_base + off
                    if is_utf8:
                        if sp >= len(data):
                            strings.append("")
                            continue
                        u16len = data[sp]
                        sp += 2 if (u16len & 0x80) else 1
                        if sp >= len(data):
                            strings.append("")
                            continue
                        u8len = data[sp]
                        if u8len & 0x80:
                            u8len = ((u8len & 0x7F) << 8) | data[sp + 1]
                            sp += 2
                        else:
                            sp += 1
                        strings.append(data[sp:sp + u8len].decode("utf-8", errors="replace"))
                    else:
                        if sp + 2 > len(data):
                            strings.append("")
                            continue
                        u16len = struct.unpack_from("<H", data, sp)[0]
                        if u16len & 0x8000:
                            u16len = ((u16len & 0x7FFF) << 16) | struct.unpack_from("<H", data, sp + 2)[0]
                            sp += 4
                        else:
                            sp += 2
                        strings.append(data[sp:sp + u16len * 2].decode("utf-16-le", errors="replace"))
            elif ctype == 0x0102 and pos + 36 <= len(data):
                elem_name_idx = struct.unpack_from("<i", data, pos + 20)[0]
                attr_count = struct.unpack_from("<H", data, pos + 28)[0]
                elem_name = strings[elem_name_idx] if 0 <= elem_name_idx < len(strings) else ""
                if elem_name == "manifest":
                    attr_pos = pos + 36
                    for _ in range(attr_count):
                        if attr_pos + 20 > pos + csize:
                            break
                        _, name_idx, raw_val_idx, _, _, val_type, val_data = struct.unpack_from("<iiiHBBi", data, attr_pos)
                        aname = strings[name_idx] if 0 <= name_idx < len(strings) else ""
                        if aname == "package":
                            idx = raw_val_idx if raw_val_idx >= 0 else (val_data if val_type == 3 else -1)
                            if 0 <= idx < len(strings) and PKG_RE.match(strings[idx]):
                                return strings[idx]
                        attr_pos += 20
            pos += csize
    except Exception:
        pass
    return ""


class FleetManager:
    """Coordinates Android APK slot operations, GitHub downloads, and live state."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pkg_cache_lock = threading.Lock()
        self.config = load_json_file(
            CONFIG_PATH,
            {
                "github_repo": "YOUR_USER/YOUR_REPO",
                "release_tag": "base-release",
                "download_proxy": "",
                "host": "127.0.0.1",
                "port": 8080,
                "use_su": True,
                "verify_sha256": True,
                "slots": [],
            },
        )
        self.state = load_json_file(STATE_PATH, {"active_branch": ""})
        self.dry_run = not (bool(shutil.which("pm")) or Path("/system/bin/pm").exists())
        self.sim_installed: Set[str] = set()
        self.sim_size = (720, 1280)
        self.sim_physical_density = 320
        self.sim_override_density: Optional[int] = None
        self.sim_disabled_pkgs: Set[str] = set()
        self.sim_dnd: bool = False

        self.working = False
        self.progress = 0
        self.status_msg = "DRY-RUN READY" if self.dry_run else "ENGINE READY"
        self.last_error = ""
        self.logs: List[str] = []

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        branches = self.get_branches()
        if not self.state.get("active_branch") and branches:
            self.state["active_branch"] = branches[0]["id"]
            save_json_file(STATE_PATH, self.state)

        mode_note = "DRY-RUN mode (no Android pm found)" if self.dry_run else "Android pm mode"
        self.add_log(f"APK Fleet Manager initialized ({mode_note}).")

    def add_log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        entry = f"[{stamp}] {message}"
        with self.lock:
            self.logs.append(entry)
            if len(self.logs) > MAX_LOGS:
                self.logs = self.logs[-MAX_LOGS:]

    def set_progress(self, working: bool, progress: int, status: str) -> None:
        with self.lock:
            self.working = working
            self.progress = max(0, min(100, progress))
            self.status_msg = status

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "working": self.working,
                "progress": self.progress,
                "status": self.status_msg,
                "branch": self.state.get("active_branch", ""),
                "dry_run": self.dry_run,
                "root": bool(shutil.which("su")),
                "last_error": self.last_error,
                "logs": list(self.logs[-10:]),
            }

    def get_config(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "github_repo": self._github_repo(),
                "release_tag": self._release_tag(),
                "download_proxy": self._download_proxy(),
                "use_su": bool(self.config.get("use_su", True)),
                "verify_sha256": bool(self.config.get("verify_sha256", True)),
            }

    def update_config(self, body: Dict[str, Any]) -> Tuple[bool, str]:
        repo = str(body.get("github_repo", self._github_repo())).strip()
        tag = str(body.get("release_tag", self._release_tag())).strip()
        proxy = str(body.get("download_proxy", self._download_proxy())).strip().rstrip("/")
        if not REPO_RE.match(repo):
            return False, "Invalid github_repo format (expected owner/repo)."
        if not TAG_RE.match(tag):
            return False, "Invalid release_tag format."
        if proxy and not proxy.startswith("https://"):
            return False, "Invalid download_proxy format (must start with https:// or be empty)."

        with self.lock:
            self.config["github_repo"] = repo
            self.config["release_tag"] = tag
            if "download_proxy" in body:
                self.config["download_proxy"] = proxy
            if "use_su" in body:
                self.config["use_su"] = bool(body["use_su"])
            if "verify_sha256" in body:
                self.config["verify_sha256"] = bool(body["verify_sha256"])
            save_json_file(CONFIG_PATH, self.config)
        self.add_log(f"Updated config: repo={repo}, tag={tag}, proxy={proxy or 'direct'}")
        return True, "Configuration saved."

    def _github_repo(self) -> str:
        return str(self.config.get("github_repo", "YOUR_USER/YOUR_REPO")).strip()

    def _release_tag(self) -> str:
        return str(self.config.get("release_tag", "base-release")).strip()

    def _download_proxy(self) -> str:
        proxy = str(self.config.get("download_proxy", "") or "").strip().rstrip("/")
        return proxy if proxy.startswith("https://") else ""

    def _download_threads(self) -> int:
        try:
            val = int(self.config.get("download_threads", DEFAULT_DOWNLOAD_THREADS))
        except (TypeError, ValueError):
            val = DEFAULT_DOWNLOAD_THREADS
        return max(1, min(6, val))

    def _release_asset_url(
        self,
        asset_name: str,
        use_proxy: bool = True,
        proxy_mode: str = "redirect",
        refresh: bool = False,
    ) -> str:
        repo = self._github_repo()
        tag = self._release_tag()
        proxy = self._download_proxy() if use_proxy else ""
        if proxy:
            url = f"{proxy}/releases/{tag}/{asset_name}"
            if proxy_mode == "redirect":
                url = _append_query_param(url, "redirect", "1")
            elif proxy_mode == "stream":
                url = _append_query_param(url, "stream", "1")
            if refresh:
                url = _append_query_param(url, "refresh", "1")
            return url
        return f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"

    def _active_branch(self) -> str:
        with self.lock:
            return str(self.state.get("active_branch", "")).strip()

    def _set_active_branch(self, branch: str) -> None:
        with self.lock:
            self.state["active_branch"] = branch
            save_json_file(STATE_PATH, self.state)

    def get_branches(self) -> List[Dict[str, str]]:
        repo = self._github_repo()
        if repo and repo != "YOUR_USER/YOUR_REPO":
            raw_url = f"https://raw.githubusercontent.com/{repo}/main/branches.data"
            proxy = self._download_proxy()
            urls = [raw_url]
            if proxy and repo == "ppcyt-2k/apk-fleet-manager":
                urls.append(f"{proxy}/raw/main/branches.data")
            for url in urls:
                for attempt in range(2):
                    try:
                        req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-manager/1.2"})
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            text = resp.read().decode("utf-8", errors="replace")
                        parsed = parse_branches_text(text)
                        if parsed:
                            return parsed
                    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                        if attempt == 0:
                            time.sleep(0.2 + random.uniform(0.05, 0.3))

        if BRANCHES_PATH.exists():
            return parse_branches_text(BRANCHES_PATH.read_text(encoding="utf-8", errors="replace"))
        return []

    def run_android_cmd(self, args: List[str]) -> Tuple[int, str, str]:
        """Run Android CLI command safely via su -c (if configured) or directly."""
        if self.dry_run:
            return 0, "", ""

        use_su = bool(self.config.get("use_su", True))
        if use_su and shutil.which("su"):
            quoted = " ".join(shlex.quote(a) for a in args)
            cmd = ["su", "-c", quoted]
        else:
            cmd = args

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def run_android_shell(
        self, shell_cmd: str, timeout: int = 180
    ) -> Tuple[int, str, str]:
        """Run a shell command inside su -c (or sh -c) without external binary stdin relay."""
        if self.dry_run:
            return 0, "", ""

        use_su = bool(self.config.get("use_su", True))
        if use_su and shutil.which("su"):
            cmd = ["su", "-c", shell_cmd]
        else:
            cmd = ["sh", "-c", shell_cmd]

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return proc.returncode, out, err

    def list_installed_packages(self) -> Set[str]:
        if self.dry_run:
            return set(self.sim_installed)

        rc, out, err = self.run_android_cmd(["pm", "list", "packages"])
        if rc != 0:
            self.add_log(f"pm list packages failed: {err or out}")
            return set()

        pkgs: Set[str] = set()
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.add(line[len("package:"):].strip())
        return pkgs

    def _list_packages_by_flag(self, flag: str) -> Set[str]:
        if self.dry_run:
            return set()
        rc, out, _ = self.run_android_cmd(["pm", "list", "packages", flag])
        if rc != 0 or not out:
            return set()
        pkgs: Set[str] = set()
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.add(line[len("package:"):].strip())
        return pkgs

    def _read_display_metrics(self) -> Dict[str, Any]:
        if self.dry_run:
            w, h = self.sim_size
            phys_d = self.sim_physical_density
            ovr_d = self.sim_override_density
            active_d = ovr_d if ovr_d else phys_d
            min_px = min(w, h)
            sw_dp = int(round((min_px * 160.0) / active_d)) if min_px > 0 and active_d > 0 else 0
            return {
                "width": w,
                "height": h,
                "physical_density": phys_d,
                "override_density": ovr_d,
                "density": active_d,
                "smallest_width_dp": sw_dp,
            }

        w, h = 0, 0
        rc_s, out_s, _ = self.run_android_cmd(["wm", "size"])
        if rc_s == 0 and out_s:
            phys_m = re.search(r"Physical size:\s*(\d+)\s*x\s*(\d+)", out_s, re.IGNORECASE)
            ovr_m = re.search(r"Override size:\s*(\d+)\s*x\s*(\d+)", out_s, re.IGNORECASE)
            chosen = ovr_m or phys_m or re.search(r"(\d+)\s*x\s*(\d+)", out_s)
            if chosen:
                w, h = int(chosen.group(1)), int(chosen.group(2))

        phys_d, ovr_d = 0, None
        rc_d, out_d, _ = self.run_android_cmd(["wm", "density"])
        if rc_d == 0 and out_d:
            pm_d = re.search(r"Physical density:\s*(\d+)", out_d, re.IGNORECASE)
            om_d = re.search(r"Override density:\s*(\d+)", out_d, re.IGNORECASE)
            if pm_d:
                phys_d = int(pm_d.group(1))
            if om_d:
                ovr_d = int(om_d.group(1))
            elif not pm_d:
                any_d = re.search(r"(\d+)", out_d)
                if any_d:
                    phys_d = int(any_d.group(1))

        active_d = ovr_d if ovr_d else phys_d
        min_px = min(w, h)
        sw_dp = int(round((min_px * 160.0) / active_d)) if min_px > 0 and active_d > 0 else 0
        return {
            "width": w,
            "height": h,
            "physical_density": phys_d,
            "override_density": ovr_d,
            "density": active_d,
            "smallest_width_dp": sw_dp,
        }

    def _read_dnd_enabled(self) -> bool:
        if self.dry_run:
            return self.sim_dnd
        rc, out, _ = self.run_android_cmd(["settings", "get", "global", "zen_mode"])
        return rc == 0 and out.strip() in ("1", "2", "3")

    def _set_dnd(self, enabled: bool) -> None:
        if self.dry_run:
            self.sim_dnd = enabled
            return
        mode_arg = "on" if enabled else "off"
        rc, out, err = self.run_android_cmd(["cmd", "notification", "set_dnd", mode_arg])
        if rc != 0:
            zen_val = "1" if enabled else "0"
            rc2, out2, err2 = self.run_android_cmd(["settings", "put", "global", "zen_mode", zen_val])
            if rc2 != 0:
                raise RuntimeError(f"Failed setting Do Not Disturb ({mode_arg}): {err2 or out2 or err or out}")

    def get_system_info(self) -> Dict[str, Any]:
        display = self._read_display_metrics()
        if self.dry_run:
            gp: Dict[str, Any] = {}
            for key, pkg in (("gms", GOOGLE_PLAY_PKGS[0]), ("vending", GOOGLE_PLAY_PKGS[1])):
                disabled = pkg in self.sim_disabled_pkgs
                gp[key] = {
                    "pkg": pkg,
                    "installed": True,
                    "enabled": not disabled,
                    "status": "disabled" if disabled else "enabled",
                }
        else:
            enabled_set = self._list_packages_by_flag("-e")
            disabled_set = self._list_packages_by_flag("-d")
            gp = {}
            for key, pkg in (("gms", GOOGLE_PLAY_PKGS[0]), ("vending", GOOGLE_PLAY_PKGS[1])):
                if pkg in disabled_set:
                    st, inst, en = "disabled", True, False
                elif pkg in enabled_set:
                    st, inst, en = "enabled", True, True
                else:
                    st, inst, en = "not_installed", False, False
                gp[key] = {
                    "pkg": pkg,
                    "installed": inst,
                    "enabled": en,
                    "status": st,
                }
        return {
            "display": display,
            "google_play": gp,
            "dnd": {"enabled": self._read_dnd_enabled()},
            "root": bool(shutil.which("su")),
            "dry_run": self.dry_run,
        }

    def _branch_manifest(self, branch: str) -> Dict[int, Dict[str, Any]]:
        """Return mapping of slot_id -> metadata for the given cached branch."""
        if not branch or not BRANCH_RE.match(branch):
            return {}
        branch_dir = CACHE_DIR / branch
        if not branch_dir.exists():
            return {}

        manifest_path = branch_dir / "manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                raw_slots = manifest.get("slots", [])
                filtered_items: List[Dict[str, Any]] = []
                skipped_hidden = False
                for item in raw_slots:
                    fname = str(item["file"])
                    if is_ignored_apk_name(fname):
                        skipped_hidden = True
                        continue
                    filtered_items.append(item)
                mapping: Dict[int, Dict[str, Any]] = {}
                for seq_idx, item in enumerate(filtered_items, start=1):
                    sid = seq_idx if skipped_hidden else int(item["id"])
                    fname = str(item["file"])
                    mapping[sid] = {
                        "file": fname,
                        "size": int(item.get("size", 0) or 0),
                        "sha256": str(item.get("sha256", "") or ""),
                    }
                if mapping:
                    return mapping
            except (ValueError, KeyError, OSError):
                pass

        apks = sorted(
            [
                p.name for p in branch_dir.iterdir()
                if p.is_file() and p.suffix.lower() == ".apk" and not is_ignored_apk_name(p.name)
            ],
            key=natural_sort_key,
        )
        return {idx + 1: {"file": name, "size": 0, "sha256": ""} for idx, name in enumerate(apks)}

    def _load_pkg_cache(self, branch_dir: Path) -> Dict[str, str]:
        with self.pkg_cache_lock:
            p = branch_dir / "pkg_cache.json"
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return {str(k): str(v) for k, v in data.items()}
                except (ValueError, OSError):
                    pass
            return {}

    def _save_pkg_cache(self, branch_dir: Path, cache: Dict[str, str]) -> None:
        with self.pkg_cache_lock:
            try:
                save_json_file(branch_dir / "pkg_cache.json", cache)
            except OSError:
                pass

    def _update_pkg_cache_entry(self, branch_dir: Path, apk_name: str, pkg_name: str) -> None:
        with self.pkg_cache_lock:
            p = branch_dir / "pkg_cache.json"
            cache: Dict[str, str] = {}
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        cache = {str(k): str(v) for k, v in data.items()}
                except (ValueError, OSError):
                    pass
            if cache.get(apk_name) != pkg_name:
                cache[apk_name] = pkg_name
                try:
                    save_json_file(p, cache)
                except OSError:
                    pass

    def get_clones(self) -> List[Dict[str, Any]]:
        installed_pkgs = self.list_installed_packages()
        active = self._active_branch()
        apk_map = self._branch_manifest(active)
        branch_dir = (CACHE_DIR / active) if active else None
        pkg_cache = self._load_pkg_cache(branch_dir) if branch_dir and branch_dir.is_dir() else {}
        pkg_cache_dirty = False

        configured_slots = self.config.get("slots", [])
        slots_by_id: Dict[int, Dict[str, Any]] = {}
        result: List[Dict[str, Any]] = []

        def build_entry(sid: int, configured_pkg: str, configured_apk: str) -> Dict[str, Any]:
            nonlocal pkg_cache_dirty
            meta = apk_map.get(sid, {})
            apk_name = str(configured_apk or meta.get("file", ""))
            exp_size = int(meta.get("size", 0) or 0)
            exp_sha = str(meta.get("sha256", "") or "")

            downloaded = False
            apk_path = (branch_dir / apk_name) if (branch_dir and apk_name) else None
            if apk_path and apk_path.is_file():
                if exp_size <= 0 or apk_path.stat().st_size == exp_size:
                    downloaded = True

            pkg = ""
            if downloaded and apk_path:
                extracted_pkg = extract_apk_package_name(apk_path)
                if extracted_pkg:
                    pkg = extracted_pkg
                    if pkg_cache.get(apk_name) != extracted_pkg:
                        pkg_cache[apk_name] = extracted_pkg
                        pkg_cache_dirty = True
            if not pkg and apk_name in pkg_cache:
                pkg = pkg_cache[apk_name]
            if not pkg and configured_pkg and not configured_pkg.startswith("com.example.") and not configured_pkg.endswith(".unmapped"):
                pkg = configured_pkg
            if not pkg:
                pkg = f"chua-tai.{apk_name}" if apk_name else f"slot.{sid}.unmapped"

            is_real_pkg = bool(PKG_RE.match(pkg) and not pkg.startswith("chua-tai.") and not pkg.endswith(".unmapped"))
            return {
                "id": sid,
                "pkg": pkg,
                "apk": apk_name,
                "expected_size": exp_size,
                "expected_sha256": exp_sha,
                "downloaded": downloaded,
                "installed": (pkg in installed_pkgs) if is_real_pkg else False,
                "needs_update": False,
            }

        for raw in configured_slots:
            sid = int(raw["id"])
            pkg = str(raw.get("pkg", "")).strip()
            if pkg and not PKG_RE.match(pkg):
                pkg = ""
            # Only fill configured slots when no manifest is present, or if manifest has this slot
            if apk_map and sid not in apk_map:
                continue
            entry = build_entry(sid, pkg, str(raw.get("apk", "") or ""))
            slots_by_id[sid] = entry
            result.append(entry)

        for sid in sorted(apk_map.keys()):
            if sid not in slots_by_id:
                result.append(build_entry(sid, "", ""))

        if pkg_cache_dirty and branch_dir and branch_dir.is_dir():
            self._save_pkg_cache(branch_dir, pkg_cache)

        result.sort(key=lambda x: x["id"])
        return result

    def start_action(
        self,
        action_type: str,
        value: Any,
        auto_install_qty: int = 0,
        from_slot: int = 0,
        to_slot: int = 0,
    ) -> Tuple[bool, str]:
        with self.lock:
            if self.working:
                return False, "Another task is currently running."
            self.working = True
            self.progress = 5
            self.status_msg = f"STARTING: {action_type.upper()}"
            self.last_error = ""

        thread = threading.Thread(
            target=self._run_action_worker,
            args=(action_type, value, auto_install_qty, from_slot, to_slot),
            daemon=True,
        )
        thread.start()
        return True, "Task started."

    def _run_action_worker(
        self,
        action_type: str,
        value: Any,
        auto_install_qty: int = 0,
        from_slot: int = 0,
        to_slot: int = 0,
    ) -> None:
        try:
            if action_type == "switch":
                self._action_switch(str(value))
                if from_slot > 0 and to_slot > 0:
                    self._action_install_range(from_slot, to_slot)
                elif auto_install_qty > 0:
                    installed_cnt = sum(1 for s in self.get_clones() if s.get("installed"))
                    if installed_cnt > 0:
                        self._action_update_all()
                        if installed_cnt < auto_install_qty:
                            self._action_install_more(auto_install_qty - installed_cnt)
                    else:
                        self._action_install_more(auto_install_qty)
            elif action_type == "install_one":
                self._action_install_one(int(value))
            elif action_type == "install_range":
                self._action_install_range(from_slot, to_slot, value)
            elif action_type == "install_more":
                self._action_install_more(int(value))
            elif action_type == "update_all":
                self._action_update_all()
            elif action_type == "clear_data":
                self._action_clear_data(int(value))
            elif action_type == "uninstall_one":
                self._action_uninstall_one(int(value))
            elif action_type == "sync_desired":
                self._action_sync_desired()
            elif action_type == "set_smallest_width":
                self._action_set_smallest_width(value)
            elif action_type == "reset_smallest_width":
                self._action_reset_smallest_width()
            elif action_type == "disable_google_play":
                self._action_toggle_google_play(True)
            elif action_type == "enable_google_play":
                self._action_toggle_google_play(False)
            else:
                raise ValueError(f"Unknown action type: {action_type}")
        except Exception as exc:
            with self.lock:
                self.last_error = str(exc)
            self.add_log(f"ERROR [{action_type}]: {exc}")
        finally:
            idle_msg = "DRY-RUN READY" if self.dry_run else "ENGINE READY"
            self.set_progress(False, 0, idle_msg)

    def _download_with_progress(self, url: str, dest: Path, label: str) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-manager/1.0"})
        tmp_dest = dest.with_suffix(dest.suffix + ".part")
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp, tmp_dest.open("wb") as out:
            total_hdr = resp.headers.get("Content-Length")
            total = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
            downloaded = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = 10 + int((downloaded / total) * 60)
                    self.set_progress(True, pct, f"DOWNLOADING {label} ({downloaded // (1024 * 1024)} MB)")
        tmp_dest.replace(dest)

    def _fetch_checksums(self) -> Dict[str, str]:
        primary = self._release_asset_url("checksums.sha256", use_proxy=True, proxy_mode="redirect")
        direct = self._release_asset_url("checksums.sha256", use_proxy=False)
        urls = [primary] if primary == direct else [primary, direct]
        for url in urls:
            for attempt in range(2):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-manager/1.2"})
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        return parse_checksums_text(resp.read().decode("utf-8", errors="replace"))
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt == 0:
                        time.sleep(0.25 + random.uniform(0.05, 0.4))
        return {}

    def _clean_other_branch_apks(self, active_branch: str) -> None:
        for child in CACHE_DIR.iterdir():
            if child.is_dir() and child.name != active_branch:
                for f in child.iterdir():
                    if f.is_file() and f.suffix.lower() in (".apk", ".part"):
                        f.unlink(missing_ok=True)
            elif child.is_file() and child.suffix.lower() in (".zip", ".part"):
                child.unlink(missing_ok=True)

    def _prune_stale_apks(self, branch_dir: Path, manifest: Dict[str, Any]) -> None:
        slots = manifest.get("slots", [])
        expected = {str(s["file"]): (int(s.get("size", 0) or 0), str(s.get("sha256", "") or "")) for s in slots if "file" in s}
        for f in branch_dir.iterdir():
            if f.is_file() and f.suffix.lower() == ".apk":
                if f.name not in expected:
                    f.unlink(missing_ok=True)
                    continue
                exp_size, exp_sha = expected[f.name]
                if exp_size > 0 and f.stat().st_size != exp_size:
                    f.unlink(missing_ok=True)
                    continue
                if exp_sha and compute_sha256(f) != exp_sha.lower():
                    f.unlink(missing_ok=True)

    def _download_remote_zip_entry(
        self,
        zip_url: str,
        fname: str,
        entry: Dict[str, Any],
        dest_path: Path,
        expected_sha256: str,
        slot_id: int = 0,
        threads: int = 3,
        on_bytes: Optional[Any] = None,
        resolved_url_hint: str = "",
        fallback_url: str = "",
        stream_url: str = "",
    ) -> None:
        try:
            self._download_remote_zip_entry_once(
                zip_url=zip_url,
                fname=fname,
                entry=entry,
                dest_path=dest_path,
                expected_sha256=expected_sha256,
                slot_id=slot_id,
                threads=threads,
                on_bytes=on_bytes,
                resolved_url_hint=resolved_url_hint,
                fallback_url=fallback_url,
                stream_url=stream_url,
            )
        except Exception as exc:
            if threads > 1:
                self.add_log(f"Download error for {fname} ({threads} threads: {exc}); retrying single-thread...")
                self._download_remote_zip_entry_once(
                    zip_url=zip_url,
                    fname=fname,
                    entry=entry,
                    dest_path=dest_path,
                    expected_sha256=expected_sha256,
                    slot_id=slot_id,
                    threads=1,
                    on_bytes=on_bytes,
                    resolved_url_hint="",
                    fallback_url=fallback_url,
                    stream_url=stream_url,
                )
            else:
                raise

    def _download_remote_zip_entry_once(
        self,
        zip_url: str,
        fname: str,
        entry: Dict[str, Any],
        dest_path: Path,
        expected_sha256: str,
        slot_id: int = 0,
        threads: int = 3,
        on_bytes: Optional[Any] = None,
        resolved_url_hint: str = "",
        fallback_url: str = "",
        stream_url: str = "",
    ) -> None:
        method = int(entry.get("method", 0))
        if method not in (0, 8):
            raise RuntimeError(f"Unsupported ZIP compression method {method} for {fname}")

        if resolved_url_hint:
            resolved_url = resolved_url_hint
        else:
            try:
                resolved_url, _ = _resolve_range_target(zip_url, timeout=20)
            except Exception:
                alt = stream_url or fallback_url
                if not alt or alt == zip_url:
                    raise
                resolved_url, _ = _resolve_range_target(alt, timeout=20)

        offset = int(entry["offset"])
        comp_size = int(entry["comp_size"])
        try:
            lh = _fetch_range_bytes(resolved_url, offset, offset + 29, timeout=20)
        except Exception:
            refresh_target = _append_query_param(zip_url, "refresh", "1") if self._download_proxy() and self._download_proxy() in zip_url else zip_url
            try:
                resolved_url, _ = _resolve_range_target(refresh_target, timeout=20)
            except Exception:
                alt = stream_url or fallback_url
                if not alt or alt == zip_url:
                    raise
                resolved_url, _ = _resolve_range_target(alt, timeout=20)
            lh = _fetch_range_bytes(resolved_url, offset, offset + 29, timeout=20)
        if len(lh) < 30 or lh[:4] != b"PK\x03\x04":
            raise RuntimeError(f"Invalid ZIP local header for {fname}")
        lh_nlen, lh_elen = struct.unpack_from("<HH", lh, 26)
        data_start = offset + 30 + lh_nlen + lh_elen

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        final_part = Path(str(dest_path) + ".part")
        raw_part = Path(str(dest_path) + ".deflate.part") if method == 8 else final_part
        final_part.unlink(missing_ok=True)
        raw_part.unlink(missing_ok=True)

        url_lock = threading.Lock()
        primary_url = [resolved_url]
        stream_url_state = [""]
        direct_url_state = [""]
        prog_lock = threading.Lock()
        downloaded = [0]
        speed_window: deque = deque()
        last_emit = [time.monotonic()]
        start_t = time.monotonic()

        CHUNK_BYTES = 4 * 1024 * 1024
        READ_SIZE = 65536
        CHUNK_TIMEOUT = 35 if threads <= 1 else 25

        try:
            if comp_size == 0:
                raw_part.write_bytes(b"")
            else:
                with raw_part.open("wb") as f:
                    f.truncate(comp_size)

                chunks: List[Tuple[int, int]] = []
                pos = 0
                while pos < comp_size:
                    sz = min(CHUNK_BYTES, comp_size - pos)
                    chunks.append((pos, sz))
                    pos += sz

                chunk_q: queue.Queue = queue.Queue()
                for item in chunks:
                    chunk_q.put(item)

                num_workers = 1 if len(chunks) <= 1 else max(1, min(threads, 6, len(chunks)))
                use_pwrite = hasattr(os, "pwrite")
                abort_event = threading.Event()
                proxy_base = self._download_proxy()

                def refresh_route_url(route: str) -> str:
                    if route == "stream" and stream_url:
                        target = stream_url
                    elif route == "direct" and fallback_url:
                        target = fallback_url
                    else:
                        target = _append_query_param(zip_url, "refresh", "1") if (proxy_base and proxy_base in zip_url) else zip_url
                    new_url, _ = _resolve_range_target(target, timeout=15)
                    with url_lock:
                        if route == "stream" and stream_url:
                            stream_url_state[0] = new_url
                        elif route == "direct" and fallback_url:
                            direct_url_state[0] = new_url
                        else:
                            primary_url[0] = new_url
                    return new_url

                def get_route_url(route: str) -> str:
                    if route == "stream" and stream_url:
                        with url_lock:
                            cached = stream_url_state[0]
                        return cached if cached else refresh_route_url("stream")
                    if route == "direct" and fallback_url:
                        with url_lock:
                            cached = direct_url_state[0]
                        return cached if cached else refresh_route_url("direct")
                    with url_lock:
                        return primary_url[0]

                def pick_route(attempt: int) -> str:
                    if attempt in (3, 6, 9, 12):
                        if stream_url:
                            return "stream"
                        if fallback_url:
                            return "direct"
                    elif attempt in (4, 7, 10, 13):
                        if fallback_url:
                            return "direct"
                        if stream_url:
                            return "stream"
                    return "primary"

                def record_bytes(buf: bytes) -> int:
                    n = len(buf)
                    if on_bytes is not None:
                        on_bytes(n)
                    else:
                        with prog_lock:
                            downloaded[0] += n
                            now = time.monotonic()
                            speed_window.append((now, n))
                            if now - last_emit[0] >= 0.25:
                                last_emit[0] = now
                                speed = _calc_rolling_speed(speed_window, now, start_t)
                                pct = 10 + int((downloaded[0] / comp_size) * 65)
                                mb_d = downloaded[0] // (1024 * 1024)
                                mb_t = max(1, comp_size // (1024 * 1024))
                                self.set_progress(True, pct, f"ĐANG TẢI SLOT #{slot_id} ({mb_d}/{mb_t} MB • {speed:.1f} MB/s)")
                    return n

                def fetch_chunk(rel_start: int, expected_len: int) -> None:
                    done = 0
                    slow_resets = 0
                    last_err: Optional[Exception] = None
                    max_attempts = 14
                    for attempt in range(max_attempts):
                        if done >= expected_len:
                            return
                        if abort_event.is_set():
                            raise RuntimeError("Aborted")
                        route = pick_route(attempt)
                        r_start = data_start + rel_start + done
                        r_end = data_start + rel_start + expected_len - 1
                        try:
                            cur_url = get_route_url(route)
                            try:
                                resp = _open_range(cur_url, r_start, r_end, timeout=CHUNK_TIMEOUT)
                            except urllib.error.HTTPError as he:
                                if he.code in (403, 410, 429, 500, 502, 503, 504):
                                    he.close()
                                    if he.code == 429:
                                        time.sleep(min(3.0, 0.5 * (attempt + 1)) + random.uniform(0.1, 0.8))
                                    new_url = refresh_route_url(route)
                                    resp = _open_range(new_url, r_start, r_end, timeout=CHUNK_TIMEOUT)
                                else:
                                    raise
                            with resp:
                                code = resp.getcode()
                                if code == 200:
                                    raise RangeUnsupportedError("HTTP 200")
                                if code != 206:
                                    raise RuntimeError(f"HTTP {code} downloading Range")
                                _verify_content_range(resp.headers, r_start, r_end)

                                def stream_into(write_fn: Any) -> None:
                                    nonlocal done, slow_resets
                                    attempt_start = time.monotonic()
                                    chunk_window: deque = deque()
                                    read1_fn = getattr(resp, "read1", None)
                                    while done < expected_len:
                                        if abort_event.is_set():
                                            raise RuntimeError("Aborted")
                                        want = min(READ_SIZE, expected_len - done)
                                        buf = read1_fn(want) if read1_fn is not None else resp.read(want)
                                        if not buf:
                                            break
                                        write_fn(rel_start + done, buf)
                                        n = record_bytes(buf)
                                        done += n
                                        now_t = time.monotonic()
                                        chunk_window.append((now_t, n))
                                        cutoff_t = now_t - 10.0
                                        while chunk_window and chunk_window[0][0] < cutoff_t:
                                            chunk_window.popleft()
                                        elapsed = now_t - attempt_start
                                        remaining = expected_len - done
                                        # Only reset genuinely wedged streams (<20 KB/s over last 10s),
                                        # allowing healthy 60-150 KB/s transfers under 50-device contention.
                                        if remaining > 65536 and elapsed >= 12.0:
                                            win_bytes = sum(x[1] for x in chunk_window)
                                            win_span = max(1.0, min(10.0, now_t - chunk_window[0][0]) if chunk_window else elapsed)
                                            win_bps = win_bytes / win_span
                                            if win_bps < (20 * 1024):
                                                slow_resets += 1
                                                raise _SlowStreamError(
                                                    f"Slow stream ({win_bps / 1024:.0f} KB/s over {win_span:.1f}s), resetting connection"
                                                )

                                if use_pwrite:
                                    fd = os.open(str(raw_part), os.O_RDWR)
                                    try:
                                        def write_at(off: int, data: bytes) -> None:
                                            written = 0
                                            while written < len(data):
                                                w = os.pwrite(fd, data[written:], off + written)
                                                if w <= 0:
                                                    raise OSError("os.pwrite wrote 0 bytes")
                                                written += w

                                        stream_into(write_at)
                                    finally:
                                        os.close(fd)
                                else:
                                    with raw_part.open("r+b") as wf:
                                        wf.seek(rel_start + done)

                                        def write_seq(_off: int, data: bytes) -> None:
                                            wf.write(data)

                                        stream_into(write_seq)
                            if done == expected_len:
                                return
                            last_err = EOFError(f"Short chunk {done}/{expected_len}")
                        except RangeUnsupportedError:
                            raise
                        except _SlowStreamError as exc:
                            last_err = exc
                            if attempt < max_attempts - 1:
                                time.sleep(0.2 + random.uniform(0.05, 0.4))
                            continue
                        except Exception as exc:
                            last_err = exc
                            if attempt >= 1:
                                try:
                                    refresh_route_url(route)
                                except Exception:
                                    pass
                        if attempt < max_attempts - 1:
                            backoff = min(6.0, 0.35 * (1.35 ** min(attempt, 8)))
                            time.sleep(backoff + random.uniform(0.1, 0.7))
                    raise last_err or RuntimeError("Failed Range chunk download")

                def worker_loop() -> None:
                    while not abort_event.is_set():
                        try:
                            rs, el = chunk_q.get_nowait()
                        except queue.Empty:
                            return
                        try:
                            fetch_chunk(rs, el)
                        except Exception:
                            abort_event.set()
                            raise

                with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as pool:
                    futs = [pool.submit(worker_loop) for _ in range(num_workers)]
                    for fut in concurrent.futures.as_completed(futs):
                        fut.result()

            if method == 8:
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                with raw_part.open("rb") as rf, final_part.open("wb") as wf:
                    while True:
                        chunk = rf.read(131072)
                        if not chunk:
                            break
                        wf.write(decomp.decompress(chunk))
                    wf.write(decomp.flush())
                raw_part.unlink(missing_ok=True)

            expected_crc = entry.get("crc32")
            if expected_crc is not None:
                actual_crc = compute_crc32(final_part)
                if actual_crc != (int(expected_crc) & 0xFFFFFFFF):
                    raise ValueError(
                        f"CRC-32 mismatch for {fname}: expected {int(expected_crc) & 0xFFFFFFFF:#010x}, got {actual_crc:#010x}"
                    )

            if self.config.get("verify_sha256", True) and expected_sha256:
                actual = compute_sha256(final_part)
                if actual != expected_sha256.lower():
                    raise ValueError(f"SHA-256 mismatch for {fname}: expected {expected_sha256}, got {actual}")

            final_part.replace(dest_path)
        except Exception:
            raw_part.unlink(missing_ok=True)
            final_part.unlink(missing_ok=True)
            raise

    def _action_switch(self, branch: str) -> None:
        if not BRANCH_RE.match(branch):
            raise ValueError(f"Invalid branch name: {branch}")

        repo = self._github_repo()
        tag = self._release_tag()
        if repo == "YOUR_USER/YOUR_REPO":
            raise ValueError("github_repo is still set to YOUR_USER/YOUR_REPO in config.json")

        zip_name = f"{branch}.zip"
        primary_url = self._release_asset_url(zip_name, use_proxy=True, proxy_mode="redirect")
        stream_url = self._release_asset_url(zip_name, use_proxy=True, proxy_mode="stream")
        direct_url = self._release_asset_url(zip_name, use_proxy=False)
        active_url = primary_url
        zip_path = CACHE_DIR / zip_name
        extract_dir = CACHE_DIR / branch

        self._clean_other_branch_apks(branch)

        self.add_log(f"Reading index for {branch} (HTTP Range via {'CF proxy->CDN' if primary_url != direct_url else 'GitHub'})...")
        self.set_progress(True, 20, f"ĐANG ĐỌC MỤC LỤC {branch}")
        try:
            try:
                idx = fetch_remote_zip_index(primary_url, timeout=20)
            except Exception as proxy_err:
                if primary_url == direct_url:
                    raise
                self.add_log(f"Proxy redirect index error ({proxy_err}); trying proxy stream / GitHub direct...")
                try:
                    active_url = stream_url
                    idx = fetch_remote_zip_index(stream_url, timeout=20)
                except Exception:
                    active_url = direct_url
                    idx = fetch_remote_zip_index(direct_url, timeout=20)
            extract_dir.mkdir(parents=True, exist_ok=True)
            save_json_file(
                extract_dir / "remote_index.json",
                {"zip_url": active_url, "total_size": idx["total_size"], "entries": idx["entries"]},
            )

            manifest_obj: Optional[Dict[str, Any]] = None
            if idx.get("manifest_json"):
                try:
                    parsed = json.loads(idx["manifest_json"])
                    if isinstance(parsed, dict) and isinstance(parsed.get("slots"), list):
                        clean_slots: List[Dict[str, Any]] = []
                        for item in parsed["slots"]:
                            if not isinstance(item, dict):
                                continue
                            fn = str(item.get("file", "") or "")
                            if is_ignored_apk_name(fn):
                                continue
                            clean_item = dict(item)
                            clean_item["id"] = len(clean_slots) + 1
                            clean_slots.append(clean_item)
                        if clean_slots:
                            parsed["slots"] = clean_slots
                            manifest_obj = parsed
                except ValueError:
                    manifest_obj = None

            if manifest_obj is None:
                apk_names = sorted(
                    [
                        k for k in idx["entries"].keys()
                        if k.lower().endswith(".apk")
                        and "/" not in k
                        and not is_ignored_apk_name(k)
                    ],
                    key=natural_sort_key,
                )
                if not apk_names:
                    apk_names = sorted(
                        [
                            k for k in idx["entries"].keys()
                            if k.lower().endswith(".apk")
                            and not k.startswith("__MACOSX/")
                            and ".." not in k.split("/")
                            and not is_ignored_apk_name(k)
                        ],
                        key=lambda k: natural_sort_key(k.rsplit("/", 1)[-1]),
                    )
                manifest_obj = {
                    "branch": branch,
                    "label": branch,
                    "slots": [
                        {
                            "id": i + 1,
                            "file": fn,
                            "size": idx["entries"][fn]["uncomp_size"],
                            "sha256": "",
                        }
                        for i, fn in enumerate(apk_names)
                    ],
                }

            save_json_file(extract_dir / "manifest.json", manifest_obj)
            self._prune_stale_apks(extract_dir, manifest_obj)
            self._set_active_branch(branch)
            self.add_log(f"Switched active branch to '{branch}' (on-demand Range mode).")
            return
        except RangeUnsupportedError:
            self.add_log("Server does not support HTTP Range; falling back to full .zip download.")

        self.add_log(f"Downloading {branch}...")
        self.set_progress(True, 10, f"DOWNLOADING {branch}")
        try:
            self._download_with_progress(active_url, zip_path, branch)
        except Exception as dl_err:
            if active_url == direct_url:
                raise
            self.add_log(f"Proxy download error ({dl_err}); falling back to GitHub direct...")
            self._download_with_progress(direct_url, zip_path, branch)

        if self.config.get("verify_sha256", True):
            self.set_progress(True, 75, f"VERIFYING {branch}")
            checksums = self._fetch_checksums()
            expected = checksums.get(zip_name)
            if expected:
                actual = compute_sha256(zip_path)
                if actual != expected:
                    zip_path.unlink(missing_ok=True)
                    raise ValueError(f"SHA-256 mismatch for {zip_name}: expected {expected}, got {actual}")
                self.add_log(f"SHA-256 verified for {zip_name}.")
            else:
                self.add_log(f"No checksum entry found for {zip_name}; skipping SHA-256 check.")

        self.set_progress(True, 85, f"EXTRACTING {branch}")
        if extract_dir.exists():
            shutil.rmtree(extract_dir)
        files = safe_extract_zip(zip_path, extract_dir)
        zip_path.unlink(missing_ok=True)

        self._set_active_branch(branch)
        self.add_log(f"Switched active branch to '{branch}' ({len(files)} files extracted).")

    def _find_slot(self, slot_id: int) -> Dict[str, Any]:
        for item in self.get_clones():
            if item["id"] == slot_id:
                return item
        raise ValueError(f"Slot #{slot_id} not found.")

    def _resolve_slot_apk(
        self,
        slot: Dict[str, Any],
        threads: int = 8,
        on_bytes: Optional[Any] = None,
        resolved_url_hint: str = "",
    ) -> Path:
        branch = self._active_branch()
        if not branch or not BRANCH_RE.match(branch):
            raise ValueError("No active branch selected. Switch branch first.")

        branch_dir = CACHE_DIR / branch
        if not branch_dir.exists():
            raise ValueError(f"Branch '{branch}' is not cached yet. Click SWITCH first.")

        apk_name = slot.get("apk")
        if not apk_name:
            raise ValueError(f"No APK file mapped for Slot #{slot['id']} in branch '{branch}'.")

        apk_path = (branch_dir / apk_name).resolve()
        if os.path.commonpath([str(branch_dir.resolve()), str(apk_path)]) != str(branch_dir.resolve()):
            raise ValueError("Invalid APK path.")

        exp_size = int(slot.get("expected_size", 0) or 0)
        exp_sha = str(slot.get("expected_sha256", "") or "")
        ridx_path = branch_dir / "remote_index.json"
        ridx_cache: Optional[Dict[str, Any]] = None
        if ridx_path.is_file():
            try:
                ridx_cache = json.loads(ridx_path.read_text(encoding="utf-8"))
            except ValueError:
                ridx_cache = None

        if apk_path.exists():
            stale = False
            if exp_size > 0 and apk_path.stat().st_size != exp_size:
                stale = True
            elif self.config.get("verify_sha256", True) and exp_sha:
                if compute_sha256(apk_path) != exp_sha.lower():
                    stale = True
            elif ridx_cache:
                ent = ridx_cache.get("entries", {}).get(apk_name)
                if ent and ent.get("crc32") is not None:
                    if compute_crc32(apk_path) != (int(ent["crc32"]) & 0xFFFFFFFF):
                        stale = True
            if stale:
                self.add_log(f"Cached {apk_name} failed integrity check; re-downloading...")
                apk_path.unlink(missing_ok=True)

        if not apk_path.exists():
            if not ridx_cache:
                raise ValueError(f"APK file missing and no remote_index.json: {apk_path}")
            entries_map = ridx_cache.get("entries", {})
            entry = entries_map.get(apk_name)
            if not entry:
                matches = [
                    v for k, v in entries_map.items()
                    if not k.startswith("__MACOSX/") and (k == apk_name or k.rsplit("/", 1)[-1] == apk_name)
                ]
                if len(matches) == 1:
                    entry = matches[0]
            if not entry:
                raise ValueError(f"{apk_name} not found in remote_index.json for branch '{branch}'.")
            direct_url = self._release_asset_url(f"{branch}.zip", use_proxy=False)
            if self._download_proxy():
                zip_url = self._release_asset_url(f"{branch}.zip", use_proxy=True, proxy_mode="redirect")
                stream_url = self._release_asset_url(f"{branch}.zip", use_proxy=True, proxy_mode="stream")
            else:
                zip_url = str(ridx_cache.get("zip_url") or direct_url)
                stream_url = ""
            self.add_log(f"Downloading {apk_name} on-demand ({threads} threads)...")
            fallback_arg = direct_url if zip_url != direct_url else ""
            stream_arg = stream_url if (stream_url and stream_url != zip_url) else ""
            self._download_remote_zip_entry(
                zip_url=zip_url,
                fname=apk_name,
                entry=entry,
                dest_path=apk_path,
                expected_sha256=exp_sha,
                slot_id=int(slot["id"]),
                threads=threads,
                on_bytes=on_bytes,
                resolved_url_hint=resolved_url_hint,
                fallback_url=fallback_arg,
                stream_url=stream_arg,
            )
            extracted_pkg = extract_apk_package_name(apk_path)
            if extracted_pkg:
                self._update_pkg_cache_entry(branch_dir, apk_name, extracted_pkg)
                slot["pkg"] = extracted_pkg

        if not apk_path.exists():
            raise ValueError(f"APK file missing: {apk_path}")
        return apk_path

    def _install_slot_file(self, slot: Dict[str, Any], apk_path: Path) -> None:
        pkg = str(slot.get("pkg", "") or apk_path.name)
        self.add_log(f"Installing Slot #{slot['id']} ({pkg}) using {apk_path.name}...")

        if self.dry_run:
            time.sleep(0.4)
            if PKG_RE.match(pkg) and not pkg.startswith("chua-tai."):
                self.sim_installed.add(pkg)
            self.add_log(f"[DRY-RUN] Installed Slot #{slot['id']} ({pkg}).")
            return

        def format_pm_error(raw_msg: str) -> str:
            if "INSTALL_PARSE_FAILED_NO_CERTIFICATES" in raw_msg or "did not verify" in raw_msg:
                return f"pm install failed: {raw_msg} (File APK đã tải khớp 100% CRC-32/SHA-256 — lỗi do bản thân file APK gốc bị hỏng chữ ký Android v3, cần kiểm tra hoặc thay file APK gốc.)"
            return f"pm install failed: {raw_msg}"

        def combine_out(out: str, err: str) -> str:
            return "\n".join(x for x in (err, out) if x).strip()

        def is_pm_success(rc: int, combined: str) -> bool:
            return rc == 0 and "Failure [" not in combined

        def resolve_conflict_pkg(combined: str) -> str:
            m = re.search(r"Package\s+([a-zA-Z0-9._]+)\s+signatures", combined)
            if m and PKG_RE.match(m.group(1)):
                return m.group(1)
            real_pkg = extract_apk_package_name(apk_path)
            if real_pkg and PKG_RE.match(real_pkg):
                return real_pkg
            if PKG_RE.match(pkg) and not pkg.startswith("chua-tai."):
                return pkg
            return ""

        apk_size = apk_path.stat().st_size

        def attempt_stream_install() -> Tuple[bool, str]:
            shell_cmd = f"cat {shlex.quote(str(apk_path))} | pm install -r -S {apk_size}"
            rc, out, err = self.run_android_shell(shell_cmd, timeout=180)
            combined = combine_out(out, err)
            return is_pm_success(rc, combined), combined

        def attempt_tmp_install() -> Tuple[bool, str]:
            tmp_apk = f"/data/local/tmp/apk_fleet_{slot['id']}.apk"
            try:
                rc, out, err = self.run_android_cmd(["cp", str(apk_path), tmp_apk])
                if rc != 0:
                    return False, f"Failed copying APK to tmp: {combine_out(out, err)}"
                self.run_android_cmd(["chmod", "644", tmp_apk])
                self.run_android_cmd(["chcon", "u:object_r:shell_data_file:s0", tmp_apk])
                rc, out, err = self.run_android_cmd(["pm", "install", "-r", tmp_apk])
                combined = combine_out(out, err)
                return is_pm_success(rc, combined), combined
            finally:
                self.run_android_cmd(["rm", "-f", tmp_apk])

        use_stream = True
        ok, combined = attempt_stream_install()
        if not ok and ("Unknown option" in combined or "unknown option" in combined):
            use_stream = False
            ok, combined = attempt_tmp_install()

        if not ok and (
            "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in combined
            or "signatures do not match" in combined
            or "INSTALL_FAILED_VERSION_DOWNGRADE" in combined
        ):
            conflict_pkg = resolve_conflict_pkg(combined)
            if conflict_pkg:
                self.add_log(
                    f"Slot #{slot['id']} ({conflict_pkg}) differs from installed signature/version; uninstalling old build and reinstalling..."
                )
                self.run_android_cmd(["pm", "uninstall", conflict_pkg])
                ok, combined = attempt_stream_install() if use_stream else attempt_tmp_install()

        if not ok:
            raise RuntimeError(format_pm_error(combined))

        self.add_log(f"Slot #{slot['id']} ({pkg}) installed successfully.")

    def _install_slot(self, slot: Dict[str, Any]) -> None:
        single_threads = min(4, max(2, self._download_threads() + 1))
        apk_path = self._resolve_slot_apk(slot, threads=single_threads, on_bytes=None)
        self._install_slot_file(slot, apk_path)

    def _deploy_slots_parallel(self, targets: List[Dict[str, Any]], label_prefix: str) -> None:
        if len(targets) == 1:
            self._install_slot(targets[0])
            return

        total_count = len(targets)
        max_parallel_files = 1
        per_file_threads = self._download_threads()
        total_bytes = sum(int(s.get("expected_size", 0) or 0) for s in targets if not s.get("downloaded"))

        shared_resolved_url = ""
        branch = self._active_branch()
        if branch and BRANCH_RE.match(branch):
            ridx_path = CACHE_DIR / branch / "remote_index.json"
            if self._download_proxy():
                zip_url = self._release_asset_url(f"{branch}.zip", use_proxy=True, proxy_mode="redirect")
            else:
                zip_url = self._release_asset_url(f"{branch}.zip", use_proxy=False)
                if ridx_path.is_file():
                    try:
                        rc_data = json.loads(ridx_path.read_text(encoding="utf-8"))
                        if isinstance(rc_data, dict) and rc_data.get("zip_url"):
                            zip_url = str(rc_data["zip_url"])
                    except ValueError:
                        pass
            try:
                shared_resolved_url, _ = _resolve_range_target(zip_url, timeout=15)
            except Exception:
                shared_resolved_url = ""

        batch_lock = threading.Lock()
        downloaded_bytes = [0]
        speed_samples: deque = deque()
        files_downloaded = [0]
        files_installed = [0]
        active_dl = [0]
        last_emit = [time.monotonic()]
        start_t = time.monotonic()
        slot_errors: List[str] = []
        install_q: queue.Queue = queue.Queue()

        def emit_status(force: bool = False) -> None:
            with batch_lock:
                now = time.monotonic()
                if not force and now - last_emit[0] < 0.25:
                    return
                last_emit[0] = now
                speed = _calc_rolling_speed(speed_samples, now, start_t)
                dl_cnt = files_downloaded[0]
                inst_cnt = files_installed[0]
                act_cnt = active_dl[0]
                mb_d = downloaded_bytes[0] // (1024 * 1024)
                mb_t = max(1, total_bytes // (1024 * 1024)) if total_bytes > 0 else 0

                if dl_cnt < total_count:
                    dl_part = (downloaded_bytes[0] / total_bytes) if total_bytes > 0 else (dl_cnt / total_count)
                    pct = 8 + int(min(1.0, dl_part) * 72) + int((inst_cnt / total_count) * 15)
                    size_txt = f"{mb_d}/{mb_t} MB" if mb_t > 0 else f"{mb_d} MB"
                    msg = f"TẢI ĐA LUỒNG {per_file_threads}x ({size_txt} • {speed:.1f} MB/s) | CÀI {inst_cnt}/{total_count}"
                else:
                    pct = 80 + int((inst_cnt / total_count) * 18)
                    msg = f"{label_prefix} {inst_cnt}/{total_count}"
            self.set_progress(True, min(98, pct), msg)

        def on_delta(delta: int) -> None:
            with batch_lock:
                downloaded_bytes[0] += delta
                speed_samples.append((time.monotonic(), delta))
            emit_status(force=False)

        def download_worker(slot: Dict[str, Any]) -> None:
            with batch_lock:
                active_dl[0] += 1
            emit_status(force=True)
            try:
                apk_path = self._resolve_slot_apk(
                    slot,
                    threads=per_file_threads,
                    on_bytes=on_delta,
                    resolved_url_hint=shared_resolved_url,
                )
                install_q.put((slot, apk_path))
            except Exception as exc:
                err_txt = f"Slot #{slot['id']}: {exc}"
                self.add_log(f"ERROR [{err_txt}]")
                with batch_lock:
                    slot_errors.append(err_txt)
            finally:
                with batch_lock:
                    files_downloaded[0] += 1
                    active_dl[0] = max(0, active_dl[0] - 1)
                emit_status(force=True)

        def install_worker() -> None:
            while True:
                item = install_q.get()
                try:
                    if item is None:
                        return
                    slot, apk_path = item
                    self._install_slot_file(slot, apk_path)
                    with batch_lock:
                        files_installed[0] += 1
                    emit_status(force=True)
                except Exception as exc:
                    err_txt = f"Slot #{slot['id']}: {exc}"
                    self.add_log(f"ERROR [{err_txt}]")
                    with batch_lock:
                        slot_errors.append(err_txt)
                finally:
                    install_q.task_done()

        self.add_log(f"Starting parallel deploy: {total_count} file(s), up to {max_parallel_files} files at once...")
        emit_status(force=True)
        installer_thread = threading.Thread(target=install_worker, daemon=True)
        installer_thread.start()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_parallel_files) as pool:
                futs = [pool.submit(download_worker, s) for s in targets]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
        finally:
            install_q.put(None)
            installer_thread.join()

        if slot_errors:
            raise RuntimeError("Hoàn tất một phần — lỗi: " + " | ".join(slot_errors))

    def _ensure_active_branch_indexed(self) -> None:
        branch = self._active_branch()
        if not branch:
            branches = self.get_branches()
            if branches:
                branch = branches[0]["id"]
                self._set_active_branch(branch)
        if branch and not self._branch_manifest(branch):
            self._action_switch(branch)

    def _action_install_one(self, slot_id: int) -> None:
        self._ensure_active_branch_indexed()
        slot = self._find_slot(slot_id)
        self.set_progress(True, 35, f"INSTALLING SLOT #{slot_id}")
        self._install_slot(slot)
        self.set_progress(True, 100, f"INSTALLED SLOT #{slot_id}")

    def _action_install_range(self, from_slot: int, to_slot: int, raw_value: Any = None) -> None:
        self._ensure_active_branch_indexed()
        if (from_slot <= 0 or to_slot <= 0) and raw_value is not None:
            m = re.match(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$", str(raw_value))
            if m:
                from_slot = int(m.group(1))
                to_slot = int(m.group(2))
        if from_slot <= 0 or to_slot <= 0:
            raise ValueError("Phạm vi Tab không hợp lệ.")
        lo, hi = min(from_slot, to_slot), max(from_slot, to_slot)
        targets = [s for s in self.get_clones() if lo <= int(s["id"]) <= hi and s.get("apk")]
        if not targets:
            raise ValueError(f"Không tìm thấy Slot nào trong phạm vi #{lo} → #{hi}.")
        self._deploy_slots_parallel(targets, "ĐANG CÀI ĐẶT")
        self.add_log(f"Range deploy #{lo}->#{hi} completed ({len(targets)} slot(s)).")

    def _action_install_more(self, qty: int) -> None:
        self._ensure_active_branch_indexed()
        if qty < 1:
            raise ValueError("Quantity must be at least 1.")
        targets = [s for s in self.get_clones() if not s["installed"] and s.get("apk")][:qty]
        if not targets:
            self.add_log("No available un-installed slots to deploy.")
            return

        self._deploy_slots_parallel(targets, "ĐANG CÀI ĐẶT")
        self.add_log(f"Batch deploy completed ({len(targets)} slot(s)).")

    def _action_update_all(self) -> None:
        targets = [s for s in self.get_clones() if s["installed"] and s.get("apk")]
        if not targets:
            self.add_log("No installed slots to update.")
            return

        self._deploy_slots_parallel(targets, "ĐANG CẬP NHẬT")
        self.add_log(f"Updated {len(targets)} installed slot(s).")

    def _action_clear_data(self, slot_id: int) -> None:
        slot = self._find_slot(slot_id)
        pkg = slot["pkg"]
        if not PKG_RE.match(pkg):
            raise ValueError(f"Invalid package name: {pkg}")
        self.set_progress(True, 50, f"CLEARING DATA #{slot_id}")

        if self.dry_run:
            time.sleep(0.3)
            self.add_log(f"[DRY-RUN] Cleared app data for Slot #{slot_id} ({pkg}).")
            return

        rc, out, err = self.run_android_cmd(["pm", "clear", pkg])
        if rc != 0:
            raise RuntimeError(f"pm clear failed: {err or out}")
        self.add_log(f"Cleared app data for Slot #{slot_id} ({pkg}).")

    def _action_uninstall_one(self, slot_id: int) -> None:
        slot = self._find_slot(slot_id)
        pkg = slot["pkg"]
        if not PKG_RE.match(pkg):
            raise ValueError(f"Invalid package name: {pkg}")
        self.set_progress(True, 50, f"UNINSTALLING #{slot_id}")

        if self.dry_run:
            time.sleep(0.3)
            self.sim_installed.discard(pkg)
            self.add_log(f"[DRY-RUN] Uninstalled Slot #{slot_id} ({pkg}).")
            return

        rc, out, err = self.run_android_cmd(["pm", "uninstall", pkg])
        if rc != 0:
            raise RuntimeError(f"pm uninstall failed: {err or out}")
        self.add_log(f"Uninstalled Slot #{slot_id} ({pkg}).")

    def _action_sync_desired(self) -> None:
        repo = self._github_repo()
        if not repo or repo == "YOUR_USER/YOUR_REPO":
            raise ValueError("github_repo is not configured.")

        url = f"https://raw.githubusercontent.com/{repo}/main/desired_state.json"
        proxy = self._download_proxy()
        urls = [url]
        if proxy and repo == "ppcyt-2k/apk-fleet-manager":
            urls.append(f"{proxy}/raw/main/desired_state.json")
        self.set_progress(True, 15, "SYNCING desired_state.json")
        desired = None
        last_exc: Optional[Exception] = None
        for cand_url in urls:
            for attempt in range(2):
                try:
                    req = urllib.request.Request(cand_url, headers={"User-Agent": "apk-fleet-manager/1.2"})
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        desired = json.loads(resp.read().decode("utf-8", errors="replace"))
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0:
                        time.sleep(0.2 + random.uniform(0.05, 0.3))
            if desired is not None:
                break
        if desired is None:
            raise last_exc or RuntimeError("Failed fetching desired_state.json")

        target_branch = str(desired.get("branch", "")).strip()
        revision = int(desired.get("revision", 0))
        auto_update = bool(desired.get("auto_update_installed", True))
        last_rev = int(self.state.get("last_sync_revision", 0))
        active = self._active_branch()

        if target_branch and (target_branch != active or revision > last_rev):
            self._action_switch(target_branch)
            if auto_update:
                self._action_update_all()
        elif revision > last_rev and auto_update:
            self._action_update_all()
        else:
            self.add_log(f"Already up-to-date (revision={revision}, branch={active}).")

        with self.lock:
            self.state["last_sync_revision"] = revision
            save_json_file(STATE_PATH, self.state)

    def _action_set_smallest_width(self, raw_dp: Any) -> None:
        try:
            target_dp = int(str(raw_dp).strip())
        except (TypeError, ValueError):
            raise ValueError("Độ rộng nhỏ nhất (dp) phải là số nguyên.")
        if target_dp < 240 or target_dp > 1600:
            raise ValueError("Độ rộng nhỏ nhất (dp) phải nằm trong khoảng 240 - 1600.")

        metrics = self._read_display_metrics()
        w, h = int(metrics.get("width", 0) or 0), int(metrics.get("height", 0) or 0)
        if w <= 0 or h <= 0:
            raise RuntimeError("Không đọc được kích thước màn hình (wm size).")

        min_px = min(w, h)
        target_density = max(72, int(round((min_px * 160.0) / target_dp)))
        self.set_progress(True, 50, f"ĐANG ĐỔI ĐỘ RỘNG {target_dp} dp ({target_density} dpi)...")

        if self.dry_run:
            time.sleep(0.2)
            self.sim_override_density = target_density
            self.add_log(f"[DRY-RUN] Set smallest width {target_dp} dp (density={target_density} dpi on {w}x{h}).")
            return

        rc, out, err = self.run_android_cmd(["wm", "density", str(target_density)])
        if rc != 0:
            raise RuntimeError(f"wm density failed: {err or out}")
        actual = self._read_display_metrics()
        self.add_log(
            f"Smallest width updated: target={target_dp} dp, density={target_density} dpi, actual={actual.get('smallest_width_dp', target_dp)} dp."
        )

    def _action_reset_smallest_width(self) -> None:
        self.set_progress(True, 50, "ĐANG KHÔI PHỤC ĐỘ RỘNG MẶC ĐỊNH...")
        if self.dry_run:
            time.sleep(0.2)
            self.sim_override_density = None
            self.add_log("[DRY-RUN] Reset display density to physical default.")
            return

        rc, out, err = self.run_android_cmd(["wm", "density", "reset"])
        if rc != 0:
            raise RuntimeError(f"wm density reset failed: {err or out}")
        actual = self._read_display_metrics()
        self.add_log(f"Display density reset to default ({actual.get('smallest_width_dp', 0)} dp).")

    def _action_toggle_google_play(self, disable: bool) -> None:
        verb = "TẮT" if disable else "BẬT"
        self.set_progress(True, 40, f"ĐANG {verb} GOOGLE PLAY...")
        if self.dry_run:
            time.sleep(0.2)
            for pkg in GOOGLE_PLAY_PKGS:
                if disable:
                    self.sim_disabled_pkgs.add(pkg)
                else:
                    self.sim_disabled_pkgs.discard(pkg)
            self._set_dnd(disable)
            self.add_log(
                f"[DRY-RUN] {'Disabled' if disable else 'Enabled'} Google Play Services & Play Store "
                f"(Do Not Disturb {'ON' if disable else 'OFF'})."
            )
            return

        installed = self._list_packages_by_flag("-e") | self._list_packages_by_flag("-d")
        targets = [p for p in GOOGLE_PLAY_PKGS if p in installed]
        if not targets:
            self.add_log("Google Play Services / Google Play Store not found on this device.")
        else:
            for idx, pkg in enumerate(targets):
                self.set_progress(True, 45 + idx * 20, f"ĐANG {verb} {pkg}...")
                if disable:
                    rc, out, err = self.run_android_cmd(["pm", "disable-user", "--user", "0", pkg])
                    if rc != 0:
                        rc, out, err = self.run_android_cmd(["pm", "disable", pkg])
                    if rc != 0:
                        raise RuntimeError(f"Failed disabling {pkg}: {err or out}")
                    self.run_android_cmd(["am", "force-stop", pkg])
                else:
                    rc, out, err = self.run_android_cmd(["pm", "enable", "--user", "0", pkg])
                    if rc != 0:
                        rc, out, err = self.run_android_cmd(["pm", "enable", pkg])
                    if rc != 0:
                        raise RuntimeError(f"Failed enabling {pkg}: {err or out}")
            self.add_log(f"{'Disabled' if disable else 'Enabled'} Google packages: {', '.join(targets)}.")

        self.set_progress(True, 90, "ĐANG BẬT KHÔNG LÀM PHIỀN..." if disable else "ĐANG TẮT KHÔNG LÀM PHIỀN...")
        self._set_dnd(disable)
        self.add_log(f"{'Enabled' if disable else 'Disabled'} Do Not Disturb.")


MANAGER = FleetManager()


class FleetRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the Web UI and JSON REST endpoints."""

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr HTTP access logs to keep console readable
        return

    def _send_json(self, status_code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: Path) -> None:
        if not path.exists():
            self.send_error(404, "openUI.html not found")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route in ("/", "/openUI.html"):
            self._send_html(UI_PATH)
        elif route == "/api/status":
            self._send_json(200, MANAGER.get_status())
        elif route == "/api/clones":
            self._send_json(200, MANAGER.get_clones())
        elif route == "/api/branches":
            self._send_json(
                200,
                {
                    "branches": MANAGER.get_branches(),
                    "active": MANAGER._active_branch(),
                },
            )
        elif route == "/api/system":
            self._send_json(200, MANAGER.get_system_info())
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        route = self.path.split("?", 1)[0]
        if route != "/api/action":
            self._send_json(404, {"error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        action_type = body.get("type")
        value = body.get("value")
        try:
            auto_install_qty = int(body.get("auto_install_qty", 0) or 0)
        except (TypeError, ValueError):
            auto_install_qty = 0
        try:
            from_slot = int(body.get("from_slot", 0) or 0)
            to_slot = int(body.get("to_slot", 0) or 0)
        except (TypeError, ValueError):
            from_slot = 0
            to_slot = 0
        if not action_type:
            self._send_json(400, {"error": "Missing 'type' field"})
            return

        ok, msg = MANAGER.start_action(str(action_type), value, auto_install_qty, from_slot, to_slot)
        if not ok:
            self._send_json(409, {"error": msg})
            return
        self._send_json(202, {"ok": True, "message": msg})


def main() -> None:
    host = str(MANAGER.config.get("host", "127.0.0.1"))
    port = int(MANAGER.config.get("port", 8080))
    server = ThreadingHTTPServer((host, port), FleetRequestHandler)
    print(f"APK Fleet Manager running at http://{host}:{port} (dry_run={MANAGER.dry_run})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
