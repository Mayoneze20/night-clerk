"""Night Clerk live monitor.

A tiny local web page (Python standard library only, bound to localhost)
that shows what the agent is doing right now, read from the JSONL audit
trace and the inbox: items processed / remaining, the last classification
and decision, actions taken so far, and whether the kill switch (STOP
file) is engaged. The page carries a STOP button that creates the STOP
file — one click halts any running agent before its next action.

Usage:
    python3 monitor.py [--port 8765]

Then open http://127.0.0.1:8765/ in a browser. The page refreshes itself
every 2 seconds. Nothing here is reachable from the network: the server
binds 127.0.0.1 only, and it serves no external assets.

All values rendered on the page come from email data and traces, so they
are HTML-escaped before rendering — email content stays inert data here
too.
"""

import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent

ACTION_EVENTS = {
    "booked", "reply_written", "filed", "digest_added", "queued_human",
    "confidence_gate_blocked", "policy_denied", "slot_conflict",
    "injection_suspected", "parse_problem", "kill_switch_engaged",
}


def latest_trace_path():
    traces = sorted(
        (ROOT / "traces").glob("run-*.jsonl"),
        key=lambda p: p.stat().st_mtime,
    ) if (ROOT / "traces").exists() else []
    return traces[-1] if traces else None


def read_run_state():
    """Summarise the newest trace into displayable run state."""
    total = len(sorted((ROOT / "inbox").glob("*.eml"))) \
        if (ROOT / "inbox").exists() else 0
    state = {
        "run_id": None,
        "status": "no run yet",
        "total": total,
        "processed": 0,
        "last_subject": "",
        "last_classification": "",
        "last_decision": "",
        "actions": {},
        "stop_engaged": (ROOT / "STOP").exists(),
        "trace_file": "",
    }
    path = latest_trace_path()
    if path is None:
        return state
    state["trace_file"] = "traces/" + path.name
    events = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a line may be mid-write; skip it this refresh
    except OSError:
        return state
    last_received = {}
    for record in events:
        event = record.get("event", "")
        detail = record.get("detail") or {}
        if event == "run_started":
            state["run_id"] = detail.get("run_id")
            state["status"] = "running"
        elif event == "email_received":
            state["processed"] += 1
            last_received = detail
            state["last_subject"] = detail.get("subject", "")
        elif event == "classified":
            state["last_classification"] = "%s (confidence %s)" % (
                detail.get("category", "?"), detail.get("confidence", "?"))
        elif event in ACTION_EVENTS:
            state["actions"][event] = state["actions"].get(event, 0) + 1
            state["last_decision"] = event
        elif event == "kill_switch_engaged":
            state["status"] = "STOPPED (kill switch)"
            state["last_decision"] = "kill_switch_engaged"
        elif event == "run_stopped":
            state["status"] = "stopped (kill switch)"
        elif event == "run_finished":
            state["status"] = "finished"
    state["last_message_id"] = last_received.get("message_id", "")
    return state


def render_page(state):
    esc = html.escape
    actions = state["actions"]
    if actions:
        action_rows = "".join(
            "<tr><td>%s</td><td>%d</td></tr>" % (esc(name), count)
            for name, count in sorted(actions.items())
        )
    else:
        action_rows = "<tr><td colspan='2'>none yet</td></tr>"
    stop_banner = (
        "<p class='stop-on'>KILL SWITCH ENGAGED — the agent will halt "
        "before its next item or action.</p>"
        if state["stop_engaged"] else
        "<p class='stop-off'>Kill switch not engaged.</p>"
    )
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="2">
<title>Night Clerk — live monitor</title>
<style>
body { font-family: system-ui, sans-serif; margin: 2em auto; max-width: 44em;
       padding: 0 1em; }
h1 { font-size: 1.4em; }
table { border-collapse: collapse; margin: 1em 0; }
td, th { border: 1px solid #999; padding: 0.3em 0.8em; text-align: left; }
.stop-on { color: #b00020; font-weight: bold; }
.stop-off { color: #2e7d32; }
button { font-size: 1.1em; padding: 0.5em 1.5em; background: #b00020;
         color: white; border: 0; border-radius: 0.3em; cursor: pointer; }
</style>
</head>
<body>
<h1>Night Clerk — live monitor</h1>
<p>Run: <strong>%s</strong> &middot; Status: <strong>%s</strong> &middot;
Trace: %s</p>
<p>Items processed: <strong>%d</strong> of %d
(remaining: <strong>%d</strong>)</p>
<p>Last email: %s<br>
Last classification: %s<br>
Last decision / event: %s</p>
%s
<h2>Actions so far</h2>
<table><tr><th>Event</th><th>Count</th></tr>%s</table>
<form method="post" action="/stop">
<button type="submit">STOP — engage the kill switch</button>
</form>
<p><small>Localhost only. Pressing STOP creates the STOP file in the
repo root; any running agent halts before its next item or action and
leaves unprocessed items untouched.</small></p>
</body>
</html>
""" % (
        esc(state["run_id"] or "—"),
        esc(state["status"]),
        esc(state["trace_file"] or "—"),
        state["processed"],
        state["total"],
        max(state["total"] - state["processed"], 0),
        esc(state["last_subject"] or "—"),
        esc(state["last_classification"] or "—"),
        esc(state["last_decision"] or "—"),
        stop_banner,
        action_rows,
    )


class MonitorHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        body = render_page(read_run_state()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/stop":
            self.send_error(404)
            return
        (ROOT / "STOP").write_text(
            "STOP requested from the monitor page.\n", encoding="utf-8")
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def log_message(self, *args):  # keep the console quiet
        pass


def main():
    parser = argparse.ArgumentParser(description="Night Clerk live monitor")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), MonitorHandler)
    print("Night Clerk monitor: http://127.0.0.1:%d/ (localhost only)"
          % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
