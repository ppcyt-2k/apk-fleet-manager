#!/usr/bin/env python3
"""Local HTTP API and Web UI server for APK Fleet Manager."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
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
DEFAULT_TIMEOUT = 15


def natural_sort_key(text: str) -> List[Any]:
    """Sort strings naturally so 2.apk precedes 10.apk."""
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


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


class FleetManager:
    """Coordinates Android APK slot operations, GitHub downloads, and live state."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.config = load_json_file(
            CONFIG_PATH,
            {
                "github_repo": "YOUR_USER/YOUR_REPO",
                "release_tag": "base-release",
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
            }

    def get_config(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "github_repo": self._github_repo(),
                "release_tag": self._release_tag(),
                "use_su": bool(self.config.get("use_su", True)),
                "verify_sha256": bool(self.config.get("verify_sha256", True)),
            }

    def update_config(self, body: Dict[str, Any]) -> Tuple[bool, str]:
        repo = str(body.get("github_repo", self._github_repo())).strip()
        tag = str(body.get("release_tag", self._release_tag())).strip()
        if not REPO_RE.match(repo):
            return False, "Invalid github_repo format (expected owner/repo)."
        if not TAG_RE.match(tag):
            return False, "Invalid release_tag format."

        with self.lock:
            self.config["github_repo"] = repo
            self.config["release_tag"] = tag
            if "use_su" in body:
                self.config["use_su"] = bool(body["use_su"])
            if "verify_sha256" in body:
                self.config["verify_sha256"] = bool(body["verify_sha256"])
            save_json_file(CONFIG_PATH, self.config)
        self.add_log(f"Updated config: repo={repo}, tag={tag}")
        return True, "Configuration saved."

    def _github_repo(self) -> str:
        return str(self.config.get("github_repo", "YOUR_USER/YOUR_REPO")).strip()

    def _release_tag(self) -> str:
        return str(self.config.get("release_tag", "base-release")).strip()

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
            try:
                req = urllib.request.Request(raw_url, headers={"User-Agent": "apk-fleet-manager/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    text = resp.read().decode("utf-8", errors="replace")
                parsed = parse_branches_text(text)
                if parsed:
                    return parsed
            except (urllib.error.URLError, TimeoutError, ValueError):
                pass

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

    def _branch_manifest(self, branch: str) -> Dict[int, str]:
        """Return mapping of slot_id -> apk filename for the given cached branch."""
        if not branch or not BRANCH_RE.match(branch):
            return {}
        branch_dir = CACHE_DIR / branch
        if not branch_dir.exists():
            return {}

        manifest_path = branch_dir / "manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                mapping: Dict[int, str] = {}
                for item in manifest.get("slots", []):
                    sid = int(item["id"])
                    fname = str(item["file"])
                    if (branch_dir / fname).exists():
                        mapping[sid] = fname
                if mapping:
                    return mapping
            except (ValueError, KeyError, OSError):
                pass

        apks = sorted(
            [p.name for p in branch_dir.iterdir() if p.is_file() and p.suffix.lower() == ".apk"],
            key=natural_sort_key,
        )
        return {idx + 1: name for idx, name in enumerate(apks)}

    def get_clones(self) -> List[Dict[str, Any]]:
        installed_pkgs = self.list_installed_packages()
        active = self._active_branch()
        apk_map = self._branch_manifest(active)

        configured_slots = self.config.get("slots", [])
        slots_by_id: Dict[int, Dict[str, Any]] = {}
        result: List[Dict[str, Any]] = []

        for raw in configured_slots:
            sid = int(raw["id"])
            pkg = str(raw["pkg"]).strip()
            if not PKG_RE.match(pkg):
                continue
            apk_name = str(raw.get("apk") or apk_map.get(sid, ""))
            entry = {
                "id": sid,
                "pkg": pkg,
                "apk": apk_name,
                "installed": pkg in installed_pkgs,
                "needs_update": False,
            }
            slots_by_id[sid] = entry
            result.append(entry)

        # Include extra APKs from manifest if not explicitly configured in config.json
        for sid, apk_name in sorted(apk_map.items()):
            if sid not in slots_by_id:
                placeholder_pkg = f"slot.{sid}.unmapped"
                result.append(
                    {
                        "id": sid,
                        "pkg": placeholder_pkg,
                        "apk": apk_name,
                        "installed": False,
                        "needs_update": False,
                    }
                )

        result.sort(key=lambda x: x["id"])
        return result

    def start_action(self, action_type: str, value: Any, auto_install_qty: int = 0) -> Tuple[bool, str]:
        with self.lock:
            if self.working:
                return False, "Another task is currently running."
            self.working = True
            self.progress = 5
            self.status_msg = f"STARTING: {action_type.upper()}"
            self.last_error = ""

        thread = threading.Thread(
            target=self._run_action_worker,
            args=(action_type, value, auto_install_qty),
            daemon=True,
        )
        thread.start()
        return True, "Task started."

    def _run_action_worker(self, action_type: str, value: Any, auto_install_qty: int = 0) -> None:
        try:
            if action_type == "switch":
                self._action_switch(str(value))
                if auto_install_qty > 0:
                    installed_cnt = sum(1 for s in self.get_clones() if s.get("installed"))
                    if installed_cnt > 0:
                        self._action_update_all()
                    else:
                        self._action_install_more(auto_install_qty)
            elif action_type == "install_one":
                self._action_install_one(int(value))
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
        repo = self._github_repo()
        tag = self._release_tag()
        url = f"https://github.com/{repo}/releases/download/{tag}/checksums.sha256"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-manager/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return parse_checksums_text(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError):
            return {}

    def _action_switch(self, branch: str) -> None:
        if not BRANCH_RE.match(branch):
            raise ValueError(f"Invalid branch name: {branch}")

        repo = self._github_repo()
        tag = self._release_tag()
        if repo == "YOUR_USER/YOUR_REPO":
            raise ValueError("github_repo is still set to YOUR_USER/YOUR_REPO in config.json")

        zip_name = f"{branch}.zip"
        url = f"https://github.com/{repo}/releases/download/{tag}/{zip_name}"
        zip_path = CACHE_DIR / zip_name
        extract_dir = CACHE_DIR / branch

        self.add_log(f"Downloading {branch}...")
        self.set_progress(True, 10, f"DOWNLOADING {branch}")
        self._download_with_progress(url, zip_path, branch)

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

    def _resolve_slot_apk(self, slot: Dict[str, Any]) -> Path:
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
        if not apk_path.exists():
            raise ValueError(f"APK file missing: {apk_path}")
        return apk_path

    def _install_slot(self, slot: Dict[str, Any]) -> None:
        pkg = slot["pkg"]
        if not PKG_RE.match(pkg):
            raise ValueError(f"Invalid package name: {pkg}")
        if pkg.endswith(".unmapped"):
            raise ValueError(f"Slot #{slot['id']} has no package mapped in config.json.")

        apk_path = self._resolve_slot_apk(slot)
        self.add_log(f"Installing Slot #{slot['id']} ({pkg}) using {apk_path.name}...")

        if self.dry_run:
            time.sleep(0.4)
            self.sim_installed.add(pkg)
            self.add_log(f"[DRY-RUN] Installed Slot #{slot['id']} ({pkg}).")
            return

        use_su = bool(self.config.get("use_su", True)) and bool(shutil.which("su"))
        if use_su:
            tmp_apk = f"/data/local/tmp/apk_fleet_{slot['id']}.apk"
            try:
                rc, out, err = self.run_android_cmd(["cp", str(apk_path), tmp_apk])
                if rc != 0:
                    raise RuntimeError(f"Failed copying APK to tmp: {err or out}")
                self.run_android_cmd(["chmod", "644", tmp_apk])
                rc, out, err = self.run_android_cmd(["pm", "install", "-r", tmp_apk])
                if rc != 0:
                    raise RuntimeError(f"pm install failed: {err or out}")
            finally:
                self.run_android_cmd(["rm", "-f", tmp_apk])
        else:
            rc, out, err = self.run_android_cmd(["pm", "install", "-r", str(apk_path)])
            if rc != 0:
                raise RuntimeError(f"pm install failed: {err or out}")

        self.add_log(f"Slot #{slot['id']} ({pkg}) installed successfully.")

    def _action_install_one(self, slot_id: int) -> None:
        slot = self._find_slot(slot_id)
        self.set_progress(True, 35, f"INSTALLING SLOT #{slot_id}")
        self._install_slot(slot)
        self.set_progress(True, 100, f"INSTALLED SLOT #{slot_id}")

    def _action_install_more(self, qty: int) -> None:
        if qty < 1:
            raise ValueError("Quantity must be at least 1.")
        targets = [s for s in self.get_clones() if not s["installed"] and not s["pkg"].endswith(".unmapped")][:qty]
        if not targets:
            self.add_log("No available un-installed slots to deploy.")
            return

        total = len(targets)
        for idx, slot in enumerate(targets, start=1):
            pct = int((idx - 1) / total * 90) + 10
            self.set_progress(True, pct, f"DEPLOYING {idx}/{total} (SLOT #{slot['id']})")
            self._install_slot(slot)
        self.add_log(f"Batch deploy completed ({total} slot(s)).")

    def _action_update_all(self) -> None:
        targets = [s for s in self.get_clones() if s["installed"] and not s["pkg"].endswith(".unmapped")]
        if not targets:
            self.add_log("No installed slots to update.")
            return

        total = len(targets)
        for idx, slot in enumerate(targets, start=1):
            pct = int((idx - 1) / total * 90) + 10
            self.set_progress(True, pct, f"UPDATING {idx}/{total} (SLOT #{slot['id']})")
            self._install_slot(slot)
        self.add_log(f"Updated {total} installed slot(s).")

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
        self.set_progress(True, 15, "SYNCING desired_state.json")
        req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-manager/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            desired = json.loads(resp.read().decode("utf-8", errors="replace"))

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
        if not action_type:
            self._send_json(400, {"error": "Missing 'type' field"})
            return

        ok, msg = MANAGER.start_action(str(action_type), value, auto_install_qty)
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
