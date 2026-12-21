"""Lightweight auto-reloader for bot.py (Python equivalent of nodemon)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET_SCRIPT = ROOT / "bot.py"
WATCH_SUFFIXES = {".py"}
WATCH_FILENAMES = {".env"}
IGNORE_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules"}
POLL_INTERVAL = 0.5  # seconds


def snapshot_mtimes(root: Path = ROOT) -> dict[Path, float]:
    """Collect last-modified timestamps for watched files."""
    mtimes: dict[Path, float] = {}
    for path in root.iterdir():
        if path.name in IGNORE_DIRS:
            continue
        if path.is_file() and (
            path.suffix.lower() in WATCH_SUFFIXES or path.name in WATCH_FILENAMES
        ):
            if path.resolve() == Path(__file__).resolve():
                continue
            try:
                mtimes[path] = path.stat().st_mtime
            except OSError:
                continue
    return mtimes


def start_bot() -> subprocess.Popen[bytes]:
    print(f"[dev] Starting {TARGET_SCRIPT.name}...")
    return subprocess.Popen([sys.executable, str(TARGET_SCRIPT)], cwd=str(ROOT))


def stop_bot(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def main() -> None:
    if not TARGET_SCRIPT.is_file():
        raise SystemExit(f"Could not find {TARGET_SCRIPT}")

    print("[dev] Watching *.py and .env for changes (press Ctrl+C to stop)...")
    last_mtimes = snapshot_mtimes()
    proc = start_bot()

    try:
        while True:
            time.sleep(POLL_INTERVAL)
            current_mtimes = snapshot_mtimes()
            if current_mtimes != last_mtimes:
                changed = sorted(
                    {
                        p.name
                        for p in set(current_mtimes) | set(last_mtimes)
                        if current_mtimes.get(p) != last_mtimes.get(p)
                    }
                )
                last_mtimes = current_mtimes
                print(f"\n[dev] Change detected in {', '.join(changed)} — restarting...")
                stop_bot(proc)
                proc = start_bot()
    except KeyboardInterrupt:
        print("\n[dev] Stopping bot...")
        stop_bot(proc)
        print("[dev] Stopped.")


if __name__ == "__main__":
    main()
