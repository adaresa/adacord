from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "lavalink-watchdog.sh"
SH = shutil.which("sh")

# Each probe forks a dozen processes, which takes minutes under Git Bash on Windows.
pytestmark = pytest.mark.skipif(
    SH is None or sys.platform == "win32", reason="needs a POSIX sh on Linux or macOS"
)

# Stand-ins for the commands the watchdog calls. A fake clock advances on
# sleep, and sleep fails once the call budget is spent, which ends the
# watchdog's loop under `set -e`.
STUBS = {
    "date": """#!/bin/sh
if [ "$1" = "+%s" ]; then cat "$WATCHDOG_TEST_DIR/clock"; else echo "t=$(cat "$WATCHDOG_TEST_DIR/clock")"; fi
""",
    "sleep": """#!/bin/sh
calls=$(($(cat "$WATCHDOG_TEST_DIR/sleeps") + 1))
echo "$calls" > "$WATCHDOG_TEST_DIR/sleeps"
[ "$calls" -le "$WATCHDOG_TEST_SLEEPS" ] || exit 1
echo $(($(cat "$WATCHDOG_TEST_DIR/clock") + $1)) > "$WATCHDOG_TEST_DIR/clock"
""",
    "docker": """#!/bin/sh
echo "$(cat "$WATCHDOG_TEST_DIR/clock")" >> "$WATCHDOG_TEST_DIR/restarts"
""",
    "wget": """#!/bin/sh
for arg; do url="$arg"; done
case "$url" in
  */youtube/stream/*) printf '%2048s' '' ;;
  *)
    outcome=$(head -n 1 "$WATCHDOG_TEST_DIR/plan")
    tail -n +2 "$WATCHDOG_TEST_DIR/plan" > "$WATCHDOG_TEST_DIR/plan.next"
    mv "$WATCHDOG_TEST_DIR/plan.next" "$WATCHDOG_TEST_DIR/plan"
    if [ "$outcome" = P ]; then
      printf '{"loadType":"search","data":[{"encoded":"x","info":{"identifier":"abc"}}]}'
    else
      echo "server returned error 500" >&2
      exit 1
    fi
    ;;
esac
""",
}


def run_watchdog(tmp_path: Path, plan: str, sleeps: int) -> tuple[list[int], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        stub = bin_dir / name
        stub.write_bytes(body.encode())
        stub.chmod(0o755)
    (tmp_path / "clock").write_text("0\n")
    (tmp_path / "sleeps").write_text("0\n")
    (tmp_path / "restarts").write_text("")
    (tmp_path / "plan").write_text("".join(f"{outcome}\n" for outcome in plan))

    env = {
        **os.environ,
        "WATCHDOG_TEST_DIR": tmp_path.as_posix(),
        "WATCHDOG_TEST_SLEEPS": str(sleeps),
        "LAVALINK_WATCHDOG_INTERVAL": "10",
        "LAVALINK_WATCHDOG_START_PERIOD": "10",
        "LAVALINK_WATCHDOG_FAILURES": "3",
        "LAVALINK_WATCHDOG_BACKOFF_INITIAL": "100",
        "LAVALINK_WATCHDOG_BACKOFF_MAX": "400",
        "LAVALINK_WATCHDOG_RESTART_CONTAINERS": "adacord-yt-cipher",
        "LAVALINK_WATCHDOG_STREAM_CANDIDATES": "1",
    }
    command = f'PATH="{bin_dir.as_posix()}:$PATH"; . "{SCRIPT.as_posix()}"'
    result = subprocess.run(
        [SH, "-c", command], env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode != 0, "watchdog loop should end when the sleep budget runs out"
    restarts = [int(line) for line in (tmp_path / "restarts").read_text().split()]
    return restarts, result.stdout


def test_restarts_back_off_while_probes_keep_failing(tmp_path):
    restarts, log = run_watchdog(tmp_path, plan="", sleeps=130)

    gaps = [later - earlier for earlier, later in zip(restarts, restarts[1:])]
    assert len(gaps) >= 4
    for gap, backoff in zip(gaps, [100, 200, 400, 400]):
        # A restart waits out the backoff, then fires on the next failed probe.
        assert backoff <= gap < backoff + 10
    assert "backing off 100s between restarts" in log
    assert "backing off 400s between restarts (max 400s)" in log
    assert re.search(r"probe failure \d+, next restart in \d+s", log)


def test_passing_probe_resets_backoff(tmp_path):
    # Three failures restart the stack; three more fall inside the backoff;
    # a pass resets it, so the next three failures restart right away.
    restarts, log = run_watchdog(tmp_path, plan="FFFFFFPFFF", sleeps=13)

    assert len(restarts) == 2
    assert restarts[1] - restarts[0] < 100
    assert "backing off 100s" in log
    assert "Lavalink playback probe recovered; restart backoff reset" in log
