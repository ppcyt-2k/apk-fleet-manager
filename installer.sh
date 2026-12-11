#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

REPO="${1:-${REPO:-ppcyt-2k/apk-fleet-manager}}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${HOME}/apk-fleet-manager"

if [ "$REPO" = "YOUR_USER/YOUR_REPO" ] || [ -z "$REPO" ]; then
    echo "ERROR: Please specify your GitHub repository (owner/repo)." >&2
    echo "Usage: curl -fsSL https://raw.githubusercontent.com/<USER>/<REPO>/main/installer.sh | bash -s -- <USER>/<REPO>" >&2
    exit 1
fi

if ! [[ "$REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
    echo "ERROR: Invalid repository format '$REPO'. Expected 'owner/repo'." >&2
    exit 1
fi

if ! [[ "$BRANCH" =~ ^[A-Za-z0-9._/-]+$ ]]; then
    echo "ERROR: Invalid branch name '$BRANCH'." >&2
    exit 1
fi

PYTHON_BIN="$(command -v python3 || command -v python || true)"
NEED_PYTHON=0
SSL_BROKEN=0

if [ -z "$PYTHON_BIN" ]; then
    NEED_PYTHON=1
else
    if ! "$PYTHON_BIN" -c "import ssl, urllib.request" >/dev/null 2>&1; then
        SSL_BROKEN=1
    fi
fi

if command -v curl >/dev/null 2>&1; then
    if ! curl --version >/dev/null 2>&1; then
        SSL_BROKEN=1
    fi
fi

if [ "$NEED_PYTHON" -eq 1 ] || [ "$SSL_BROKEN" -eq 1 ]; then
    echo "[*] Preparing runtime dependencies (python, openssl, ca-certificates)..."
    if command -v pkg >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive pkg update -y || true
        PKGS="openssl ca-certificates"
        if [ "$NEED_PYTHON" -eq 1 ]; then
            PKGS="python $PKGS"
        fi
        # shellcheck disable=SC2086
        DEBIAN_FRONTEND=noninteractive pkg install -y -o Dpkg::Options::="--force-confold" $PKGS
    fi
fi

PYTHON_BIN="$(command -v python3 || command -v python || true)"
if [ -z "$PYTHON_BIN" ]; then
    echo "ERROR: python3 is required but not installed." >&2
    exit 1
fi

RAW_BASE="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
mkdir -p "$INSTALL_DIR"

echo "[*] Downloading APK Fleet Manager files from ${REPO}@${BRANCH}..."
"$PYTHON_BIN" - "$RAW_BASE" "$INSTALL_DIR" <<'PYEOF'
import os
import sys
import time
import urllib.request

raw_base = sys.argv[1].rstrip("/")
install_dir = sys.argv[2]
files = ["server.py", "openUI.html", "config.json", "branches.data"]

for fname in files:
    print(f"    -> {fname}")
    url = f"{raw_base}/{fname}"
    dest = os.path.join(install_dir, fname)
    tmp = dest + ".tmp"
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "apk-fleet-installer/1.1"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if attempt < 2:
                time.sleep(2)
    if last_err is not None:
        raise last_err
PYEOF

echo "[*] Configuring github_repo=${REPO} in config.json..."
"$PYTHON_BIN" - "${INSTALL_DIR}/config.json" "$REPO" <<'PYEOF'
import json, sys
cfg_path, repo = sys.argv[1], sys.argv[2]
with open(cfg_path, "r", encoding="utf-8") as f:
    data = json.load(f)
data["github_repo"] = repo
with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PYEOF

cat > "${INSTALL_DIR}/start.sh" <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$(command -v python3 || command -v python)"
PID_FILE="${DIR}/server.pid"
LOG_FILE="${DIR}/server.log"

if [ -f "$PID_FILE" ]; then
    OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        echo "[!] Server is already running (PID $OLD_PID)."
        exit 0
    fi
    rm -f "$PID_FILE"
fi

HOST="$("$PYTHON_BIN" -c "import json; print(json.load(open('${DIR}/config.json')).get('host','127.0.0.1'))")"
PORT="$("$PYTHON_BIN" -c "import json; print(json.load(open('${DIR}/config.json')).get('port',8080))")"

if [ "${1:-}" = "--bg" ]; then
    nohup "$PYTHON_BIN" "${DIR}/server.py" > "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    echo "[+] APK Fleet Manager started in background (PID $(cat "$PID_FILE"))."
    echo "[+] Web UI: http://${HOST}:${PORT}"
    echo "[+] Logs:   ${LOG_FILE}"
else
    echo "[+] Starting APK Fleet Manager at http://${HOST}:${PORT}"
    echo "[+] Press Ctrl+C to stop."
    exec "$PYTHON_BIN" "${DIR}/server.py"
fi
EOF

cat > "${INSTALL_DIR}/stop.sh" <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="${DIR}/server.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "[!] No PID file found (${PID_FILE})."
    exit 0
fi

PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    echo "[+] Stopped APK Fleet Manager (PID $PID)."
else
    echo "[!] Process not running."
fi
rm -f "$PID_FILE"
EOF

chmod +x "${INSTALL_DIR}/start.sh" "${INSTALL_DIR}/stop.sh"

echo ""
echo "[+] Installation complete!"
echo "    Directory : ${INSTALL_DIR}"
echo "    Start UI  : ${INSTALL_DIR}/start.sh"
echo "    Start BG  : ${INSTALL_DIR}/start.sh --bg"
echo "    Stop BG   : ${INSTALL_DIR}/stop.sh"
echo "    Web URL   : http://127.0.0.1:8080"
