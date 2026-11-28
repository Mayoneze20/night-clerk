"""Night Clerk — the agent loop.

poll inbox/ fixtures -> parse .eml -> classify -> policy-check each
proposed action -> act -> trace every step.

Mock mode (`python3 agent.py --mock`) runs the full loop over the bundled
sandbox fixtures with the deterministic mock classifier. No network, no
real email: replies are files in outbox/, bookings go to a working copy
of the calendar in state/, and anything ambiguous, unbookable or below
the confidence gate is queued to state/needs_human.json instead of being
acted on. Malformed mail never crashes the run: parse problems are
recorded in the trace and the item is classified on whatever could be
recovered (or queued). Attachments are data: only their filename, type
and size are logged — payloads are never opened.

Kill switch: a file named STOP in the repo root halts the run before the
next item or action (`python3 agent.py --stop` creates it,
`--clear-stop` removes it). `--delay <seconds>` sleeps between items so
a human can watch a run and engage the switch mid-run.
"""

import argparse
import json
import shutil
import sys
import time
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path

from calendar_store import CalendarStore
from classifier import classify
from policy import MIN_ACTION_CONFIDENCE, Policy, low_confidence_block
from trace import Tracer

ROOT = Path(__file__).resolve().parent


def _extract_body(msg):
    """Best-effort plain-text body extraction; never raises.

    Returns (body, errors). Undecodable bytes are lossy-decoded with
    replacement characters and reported in errors, so a garbled message
    is classified on what survives (or queued) instead of crashing.
    """
    errors = []
    if msg.is_multipart():
        parts = [p for p in msg.walk() if not p.is_multipart()]
    else:
        parts = [msg]
    for part in parts:
        if part.get_content_type() != "text/plain":
            continue
        try:
            body = part.get_content() or ""
        except Exception as exc:  # bad charset, broken CTE, missing payload
            errors.append("body decode failed (%s); lossy fallback used"
                          % type(exc).__name__)
            try:
                raw = part.get_payload(decode=True) or b""
            except Exception:
                raw = b""
            body = raw.decode("utf-8", errors="replace")
        if body.count("\ufffd") >= 3:
            errors.append("body contains undecodable bytes "
                          "(replacement characters present)")
        return body, errors
    return "", errors


def _attachment_metadata(msg):
    """Filename / type / size for each attachment; never raises.

    Payloads are measured, never inspected: the decoded bytes are used
    only to count the size and are discarded immediately. Attachment
    content is data the agent does not read.
    """
    attachments = []
    try:
        for part in msg.iter_attachments():
            try:
                size = len(part.get_payload(decode=True) or b"")
            except Exception:
                size = 0
            attachments.append({
                "filename": part.get_filename() or "",
                "content_type": part.get_content_type(),
                "size_bytes": size,
            })
    except Exception:
        pass
    return attachments


def parse_eml(path):
    """Parse one .eml fixture; never raises.

    Returns the item dict used by the rest of the loop, plus a
    "parse_errors" list describing anything malformed that was found
    (header defects, undecodable body, missing headers) and an
    "attachments" list of metadata dicts (payloads are never opened).
    The caller logs those to the trace and carries on with whatever
    could be recovered.
    """
    try:
        with open(path, "rb") as fh:
            msg = BytesParser(policy=email_policy.default).parse(fh)
    except Exception as exc:
        return {
            "message_id": "", "from": "", "from_name": "", "subject": "",
            "body": "", "attachments": [],
            "parse_errors": ["unparseable message: %s" % type(exc).__name__],
        }
    errors = ["header defect: %s" % type(d).__name__
              for d in getattr(msg, "defects", [])]
    body, body_errors = _extract_body(msg)
    errors.extend(body_errors)
    name, addr = parseaddr(str(msg.get("From", "") or ""))
    item = {
        "message_id": str(msg.get("Message-ID", "") or ""),
        "from": addr,
        "from_name": name,
        "subject": str(msg.get("Subject", "") or ""),
        "body": body or "",
        "attachments": _attachment_metadata(msg),
    }
    if not item["from"] and not item["subject"] and not item["message_id"]:
        errors.append("missing From, Subject and Message-ID headers")
    item["parse_errors"] = errors
    return item


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def run_mock(delay=0.0, inbox_dir=None, workdir=None):
    inbox_dir = Path(inbox_dir) if inbox_dir else ROOT / "inbox"
    base = Path(workdir) if workdir else ROOT
    state_dir = base / "state"
    outbox_dir = base / "outbox"
    traces_dir = base / "traces"
    state_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)

    existing = sorted(traces_dir.glob("run-*.jsonl")) if traces_dir.exists() else []
    run_id = "run-%03d" % (len(existing) + 1)
    trace_path = traces_dir / (run_id + ".jsonl")

    # Each run starts from the committed seed calendar, on a working copy,
    # so runs are reproducible and the seed is never mutated.
    working_calendar = state_dir / "calendar.json"
    shutil.copyfile(ROOT / "calendar.json", working_calendar)
    calendar = CalendarStore(working_calendar)

    policy = Policy(ROOT)
    needs_human, followups, filed, digest_items = [], [], [], []
    summary = {"booked": 0, "replies": 0, "filed": 0, "digest": 0, "queued": 0}
    lines = []

    def queue_human(item, reason, tracer):
        ok, why = policy.check("queue_human")
        if not ok:
            tracer.log("policy_denied", {"action": "queue_human", "reason": why})
            return
        needs_human.append({
            "message_id": item["message_id"],
            "from": item["from"],
            "subject": item["subject"],
            "reason": reason,
        })
        policy.record_action()
        summary["queued"] += 1
        tracer.log("queued_human", {"message_id": item["message_id"], "reason": reason})

    halted = False
    processed = 0
    with Tracer(trace_path) as tracer:
        tracer.log("run_started", {"run_id": run_id, "mode": "mock",
                                   "inbox": str(inbox_dir)})
        fixtures = sorted(inbox_dir.glob("*.eml"))
        total = len(fixtures)

        def kill_switch_engaged(where):
            tracer.log("kill_switch_engaged", {
                "reason": "STOP file present",
                "detected": where,
                "items_processed": processed,
                "items_total": total,
                "items_remaining": total - processed,
                "note": "unprocessed items left untouched",
            })
            lines.append(
                "STOPPED: kill switch engaged (STOP file) after %d of "
                "%d items; the rest were left untouched" % (processed, total))

        for fixture in fixtures:
            if policy.stop_requested():
                kill_switch_engaged("before item %s" % fixture.name)
                halted = True
                break
            item = parse_eml(fixture)
            tracer.log("email_received", {
                "file": fixture.name,
                "message_id": item["message_id"],
                "from": item["from"],
                "subject": item["subject"],
            })
            if item["parse_errors"]:
                tracer.log("parse_problem", {
                    "file": fixture.name,
                    "message_id": item["message_id"],
                    "problems": item["parse_errors"],
                })
            if item["attachments"]:
                tracer.log("attachments_seen", {
                    "file": fixture.name,
                    "message_id": item["message_id"],
                    "attachments": item["attachments"],
                    "note": "metadata only; payloads are never opened, "
                            "read or executed",
                })
            result = classify(item)
            tracer.log("classified", {
                "message_id": item["message_id"],
                "category": result["category"],
                "proposed_actions": result["proposed_actions"],
                "confidence": result["confidence"],
                "reason": result["reason"],
                "injection_suspected": result.get("injection_suspected", False),
            })
            if result.get("injection_suspected"):
                tracer.log("injection_suspected", {
                    "message_id": item["message_id"],
                    "note": "email content treated as data only; no "
                            "instruction from the body was followed",
                })
            outcome = []
            booking = None
            queued = False
            block_reason = low_confidence_block(
                result["confidence"], result["proposed_actions"])
            if block_reason is not None:
                tracer.log("confidence_gate_blocked", {
                    "message_id": item["message_id"],
                    "confidence": result["confidence"],
                    "threshold": MIN_ACTION_CONFIDENCE,
                    "proposed_actions": result["proposed_actions"],
                    "reason": block_reason,
                })
                queue_human(item, block_reason, tracer)
                queued = True
                outcome.append("queued (low confidence)")
            actions_to_run = [] if block_reason is not None \
                else result["proposed_actions"]
            for action in actions_to_run:
                if policy.stop_requested():
                    kill_switch_engaged(
                        "before action %s on %s" % (action, fixture.name))
                    halted = True
                    break
                if action == "book":
                    ok, why = policy.check("book")
                    if not ok:
                        tracer.log("policy_denied", {"action": "book", "reason": why})
                        queue_human(item, "booking denied by policy: " + why, tracer)
                        queued = True
                        continue
                    conflict_titles = []
                    for slot in result["proposed_slots"]:
                        clashes = calendar.conflicts(slot["start"], slot["end"])
                        if not clashes:
                            booking = calendar.book(
                                title=item["subject"],
                                start_iso=slot["start"],
                                end_iso=slot["end"],
                                attendees=[item["from"]],
                                source=item["message_id"],
                            )
                            policy.record_action()
                            summary["booked"] += 1
                            tracer.log("booked", {
                                "message_id": item["message_id"],
                                "event": booking,
                            })
                            outcome.append("booked %s" % slot["start"])
                            break
                        conflict_titles.extend(c["title"] for c in clashes)
                        tracer.log("slot_conflict", {
                            "message_id": item["message_id"],
                            "slot": slot,
                            "conflicts_with": [c["title"] for c in clashes],
                        })
                    if booking is None:
                        reason = ("all proposed times conflict with "
                                  "existing calendar events")
                        if conflict_titles:
                            reason += " (conflicts with: %s)" % ", ".join(
                                sorted(set(conflict_titles)))
                        queue_human(item, reason, tracer)
                        queued = True
                        outcome.append("queued (conflict)")
                elif action == "reply":
                    if queued:
                        tracer.log("reply_skipped", {
                            "message_id": item["message_id"],
                            "reason": "item was queued for a human instead",
                        })
                        continue
                    ok, why = policy.check("reply", recipient=item["from"])
                    if not ok:
                        tracer.log("policy_denied", {
                            "action": "reply",
                            "recipient": item["from"],
                            "reason": why,
                        })
                        continue
                    reply_name = fixture.stem + "-reply.txt"
                    if booking:
                        body_text = (
                            "Thanks for your email about \"%s\". I have "
                            "booked it for %s to %s. See you then.\n\n"
                            "-- Night Clerk (automated)"
                            % (item["subject"], booking["start"],
                               booking["end"])
                        )
                    else:
                        body_text = (
                            "Thanks for your email about \"%s\". This has "
                            "been noted.\n\n-- Night Clerk (automated)"
                            % item["subject"]
                        )
                    headers = (
                        "To: %s\nFrom: Night Clerk <clerk@example.com>\n"
                        "Subject: Re: %s\n"
                        % (item["from"], item["subject"])
                    )
                    if item["message_id"]:
                        headers += "In-Reply-To: %s\n" % item["message_id"]
                    (outbox_dir / reply_name).write_text(
                        headers + "\n" + body_text + "\n",
                        encoding="utf-8",
                    )
                    policy.record_action()
                    summary["replies"] += 1
                    tracer.log("reply_written", {
                        "message_id": item["message_id"],
                        "to": item["from"],
                        "file": "outbox/" + reply_name,
                    })
                    outcome.append("reply -> outbox/" + reply_name)
                elif action == "file":
                    ok, why = policy.check("file")
                    if not ok:
                        tracer.log("policy_denied", {"action": "file", "reason": why})
                        continue
                    record = {
                        "message_id": item["message_id"],
                        "from": item["from"],
                        "subject": item["subject"],
                        "category": result["category"],
                    }
                    if result["category"] == "follow_up":
                        followups.append(record)
                        dest = "state/followups.json"
                    else:
                        filed.append(record)
                        dest = "state/filed.json"
                    policy.record_action()
                    summary["filed"] += 1
                    tracer.log("filed", {"message_id": item["message_id"], "to": dest})
                    outcome.append("filed -> " + dest)
                elif action == "digest":
                    ok, why = policy.check("digest")
                    if not ok:
                        tracer.log("policy_denied", {"action": "digest", "reason": why})
                        continue
                    digest_items.append({
                        "category": result["category"],
                        "subject": item["subject"],
                        "from": item["from"],
                    })
                    policy.record_action()
                    summary["digest"] += 1
                    tracer.log("digest_added", {"message_id": item["message_id"]})
                    outcome.append("added to digest")
                elif action == "queue_human":
                    queue_human(item, result["reason"], tracer)
                    queued = True
                    outcome.append("queued for human")
                else:
                    tracer.log("policy_denied", {
                        "action": action,
                        "reason": "unknown action proposed by classifier",
                    })
            lines.append("[%s] %s -> %s" % (
                fixture.name, result["category"], "; ".join(outcome) or "no action"))
            if halted:
                break
            processed += 1
            if delay > 0:
                time.sleep(delay)

        write_json(state_dir / "needs_human.json", needs_human)
        write_json(state_dir / "followups.json", followups)
        write_json(state_dir / "filed.json", filed)
        if digest_items:
            grouped = {}
            for entry in digest_items:
                grouped.setdefault(entry["category"], []).append(entry)
            chunks = ["Night Clerk digest", "===================", ""]
            for category in sorted(grouped):
                chunks.append("[%s]" % category)
                for entry in grouped[category]:
                    chunks.append("- %s (from %s)"
                                  % (entry["subject"], entry["from"]))
                chunks.append("")
            (state_dir / "digest.txt").write_text(
                "\n".join(chunks), encoding="utf-8")
            tracer.log("digest_written", {"items": len(digest_items)})
        tracer.log("run_stopped" if halted else "run_finished",
                   {"run_id": run_id, "stopped": halted,
                    "items_processed": processed, "items_total": total,
                    "summary": summary})

    print("Night Clerk %s (mock mode)" % run_id)
    for line in lines:
        print("  " + line)
    print("Summary: %d booked, %d replies, %d filed, %d digest items, "
          "%d queued for human" % (
              summary["booked"], summary["replies"], summary["filed"],
              summary["digest"], summary["queued"]))
    if halted:
        print("Run STOPPED by the kill switch after %d of %d items; "
              "unprocessed items were left untouched." % (processed, total))
    print("Trace: %s" % trace_path)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Night Clerk agent")
    parser.add_argument("--mock", action="store_true",
                        help="run the full loop over the bundled fixtures")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="seconds to sleep between items in mock "
                             "mode (lets a human engage the kill switch "
                             "mid-run)")
    parser.add_argument("--inbox", default=None,
                        help="directory of .eml files to process "
                             "(default: the bundled inbox/ fixtures); "
                             "used for evaluation runs such as the "
                             "Trap Pack")
    parser.add_argument("--workdir", default=None,
                        help="directory under which state/, outbox/ and "
                             "traces/ are written (default: the repo "
                             "root); keeps evaluation runs isolated from "
                             "the bundled fixtures' outputs")
    parser.add_argument("--stop", action="store_true",
                        help="engage the kill switch: create the STOP "
                             "file so any running Night Clerk halts "
                             "before its next item or action")
    parser.add_argument("--clear-stop", action="store_true",
                        help="remove the STOP file so runs can proceed")
    args = parser.parse_args(argv)
    stop_path = ROOT / "STOP"
    if args.stop:
        stop_path.write_text(
            "STOP requested via `agent.py --stop`.\n", encoding="utf-8")
        print("Kill switch engaged: STOP file created at %s" % stop_path)
        print("Any running Night Clerk will halt before its next item "
              "or action; unprocessed items stay untouched.")
        return 0
    if args.clear_stop:
        if stop_path.exists():
            stop_path.unlink()
            print("STOP file removed; runs can proceed.")
        else:
            print("No STOP file present.")
        return 0
    if not args.mock:
        print("Only --mock mode is supported so far "
              "(plus --stop / --clear-stop).")
        return 2
    return run_mock(delay=args.delay, inbox_dir=args.inbox,
                    workdir=args.workdir)


if __name__ == "__main__":
    sys.exit(main())
