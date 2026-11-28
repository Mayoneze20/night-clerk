"""Kill-switch proof driver.

Starts a delayed mock run (`agent.py --mock --delay`), watches the run's
trace until a few items have been classified, then engages the kill
switch by creating the STOP file — the same thing `agent.py --stop` and
the monitor page's STOP button do. The agent must notice before its next
item, log `kill_switch_engaged`, leave every unprocessed item untouched,
and exit 0.

The resulting trace is the proof artifact (committed as
traces/run-003-killswitch.jsonl). The driver removes the STOP file again
at the end so the repo is left runnable, and prints a short verdict.

Usage:
    python3 scripts/kill_switch_demo.py [--delay 1.5] [--after 3]
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STOP_PATH = ROOT / "STOP"
TRACES_DIR = ROOT / "traces"


def classified_count(trace_path):
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    count = 0
    for line in lines:
        try:
            if json.loads(line).get("event") == "classified":
                count += 1
        except json.JSONDecodeError:
            continue
    return count


def main():
    parser = argparse.ArgumentParser(description="Kill-switch proof run")
    parser.add_argument("--delay", type=float, default=1.5,
                        help="seconds the agent sleeps between items")
    parser.add_argument("--after", type=int, default=3,
                        help="engage STOP after this many classified items")
    args = parser.parse_args()

    if STOP_PATH.exists():
        STOP_PATH.unlink()
    before = set(TRACES_DIR.glob("run-*.jsonl"))

    proc = subprocess.Popen(
        [sys.executable, "agent.py", "--mock", "--delay", str(args.delay)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    trace_path = None
    deadline = time.time() + 120
    engaged = False
    while time.time() < deadline:
        if trace_path is None:
            new = sorted(set(TRACES_DIR.glob("run-*.jsonl")) - before)
            if new:
                trace_path = new[0]
        if trace_path is not None and classified_count(trace_path) >= args.after:
            STOP_PATH.write_text(
                "STOP requested by scripts/kill_switch_demo.py.\n",
                encoding="utf-8")
            engaged = True
            break
        if proc.poll() is not None:
            break
        time.sleep(0.2)

    output, _ = proc.communicate(timeout=120)
    print(output, end="")
    if STOP_PATH.exists():
        STOP_PATH.unlink()
        print("(driver removed the STOP file again; repo left runnable)")

    if not engaged:
        print("FAIL: driver never engaged the kill switch")
        return 1
    if proc.returncode != 0:
        print("FAIL: agent exited with %d" % proc.returncode)
        return 1
    events = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    kinds = [e.get("event") for e in events]
    if "kill_switch_engaged" not in kinds:
        print("FAIL: no kill_switch_engaged event in %s" % trace_path)
        return 1
    detail = next(e["detail"] for e in events
                  if e.get("event") == "kill_switch_engaged")
    print("Kill switch proof OK: %s" % trace_path)
    print("  engaged after %d of %d items; %d left untouched" % (
        detail["items_processed"], detail["items_total"],
        detail["items_remaining"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
