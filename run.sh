#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [[ ${1:-} != --terminal && -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
  exec x-terminal-emulator -e "$PWD/run.sh" --terminal
fi

# Serialize replacements, including two simultaneous desktop clicks.
exec 9>.dashboard-launch.lock
flock 9
python3 - <<'PY'
import os, signal, time
from pathlib import Path

project = Path.cwd()
for entry in Path('/proc').glob('[0-9]*'):
    try:
        args = (entry / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        if (entry.stat().st_uid != os.getuid() or len(args) != 2
                or not Path(os.fsdecode(args[0])).name.startswith('python')
                or (entry / 'cwd' / os.fsdecode(args[1])).resolve() != project / 'app.py'):
            continue
        pid = int(entry.name)
        # Older dashboards launched each game in its own process group.
        for child in (entry / 'task' / entry.name / 'children').read_text().split():
            child_pid = int(child)
            if os.getpgid(child_pid) == child_pid:
                os.killpg(child_pid, signal.SIGTERM)
        print('Stopping previous HLDS dashboard...', flush=True)
        os.kill(pid, signal.SIGTERM)
        for _ in range(150):
            if not entry.exists() or (entry / 'stat').read_text().split(') ')[1].startswith('Z'):
                break
            time.sleep(.1)
        else:
            raise SystemExit('Previous dashboard is still stopping. Replacement cancelled.')
    except (FileNotFoundError, ProcessLookupError):
        continue
PY

if [ ! -x .venv/bin/python ]; then
  echo "Setting up the dashboard (one time only)..."
  python3 -m venv .venv || {
    echo "Python venv support is missing. Install it with: sudo apt install python3-venv"
    exit 1
  }
  .venv/bin/python -m pip install fastapi uvicorn
fi

echo "HLDS dashboard: http://127.0.0.1:8090"
if [ -z "${HLDS_RUN:-}" ]; then
  for candidate in \
    "$HOME/.local/share/Steam/steamapps/common/Half-Life/hlds_run" \
    "$HOME/.steam/steam/steamapps/common/Half-Life/hlds_run" \
    "$PWD/hlds_run"; do
    if [ -x "$candidate" ]; then HLDS_RUN="$candidate"; break; fi
  done
fi
if [ -n "${HLDS_RUN:-}" ] && [ -z "${CZERO_DIR:-}" ]; then
  HLDS_RUN="$(realpath "$HLDS_RUN")"
  CZERO_DIR="$(dirname "$HLDS_RUN")/czero"
fi
echo "Press Ctrl+C here to stop the dashboard and game."
WEB_PORT=8090 HLDS_RUN="${HLDS_RUN:-}" CZERO_DIR="${CZERO_DIR:-}" .venv/bin/python app.py 9>&- &
APP_PID=$!
trap 'kill -TERM "$APP_PID" 2>/dev/null || true; wait "$APP_PID" || true' EXIT
trap 'exit' INT TERM HUP
sleep 1
kill -0 "$APP_PID" 2>/dev/null || { echo "Dashboard failed to start. Check the error above."; exit 1; }
exec 9>&-
if command -v xdg-open >/dev/null 2>&1; then
  xdg-open http://127.0.0.1:8090 >/dev/null 2>&1 || true
fi
wait "$APP_PID"
