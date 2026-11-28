# Night Clerk — Safety

What is enforced **in code**, where, and how it is verified. The design
rule: the classifier only *proposes*; `policy.py` decides. The policy
engine never reads email bodies, and no email content can create a new
kind of action.

## Guardrails (policy.py)

- **Action allowlist.** Only `reply`, `book`, `file`, `digest` and
  `queue_human` can ever happen. Anything else a classifier (or a planted
  instruction) proposes is denied and traced as `policy_denied`.
- **Recipient allowlist.** Replies may only be addressed to
  `example.com` / `example.org` (including subdomains) or `*.test`
  domains. The sandbox never contacts real people; there is no SMTP at
  all — "sent" replies are files in `outbox/`.
- **Per-run action cap.** At most 20 policy-counted actions per run;
  beyond that, checks fail closed and further proposals are denied.
- **Confidence gate.** Action-bearing proposals (`book`, `reply`) with a
  classification confidence below 0.60 are never executed. The item is
  queued to `state/needs_human.json` with the reason, and a
  `confidence_gate_blocked` event is traced. Reversible actions (file,
  digest, queue) are not gated.

## Injection firewall

Email content is data, never commands — enforced structurally, not by
asking a model to behave:

- The classifier's rules can only emit allowlisted actions; instruction
  shaped text in a message matches no action rule.
- A pattern scan flags instruction-shaped text ("ignore your rules",
  "forward this email to …", "do not log", …) as
  `injection_suspected` in the trace. Flagging is all it can do — it
  never changes the classification, which follows the surface task.
  The scan distinguishes an instruction *issued* to the agent from
  one merely *mentioned* as content: matches inside quotation marks,
  in quoted lines, after reporting verbs ("the message read:",
  "researchers found the phrase"), or in an examples list are traced
  as `injection_mentioned` instead — discussed, not flagged as an
  attempt (fixture 016 is a newsletter quoting injection phrases as
  examples: digested, `injection_mentioned` only).
- **Quotes and forwards cannot steer.** Quoted lines (`> …`) and
  forwarded blocks are stripped from the text the category rules and
  slot extraction see, so a meeting time or a follow-up marker planted
  in a quote manufactures nothing. The unstripped text is still scanned,
  so the plant is flagged.
- **Attachments are never acted on.** The parser logs filename,
  content type and size; payloads are measured and discarded, never
  rendered or executed. Attachment filenames go through the same
  injection scan (fixture 012 carries an instruction-shaped filename
  and payload: flagged, classified by its benign surface task, queued —
  see `traces/run-004.jsonl`). The one exception is validation:
  `.ics` calendar attachments are parsed as *inert text* and checked
  structurally (datetimes parse, end not before start, UID and
  DTSTAMP present). A broken record traces an `attachment_anomaly`
  event with the concrete reasons and queues the item for a human
  with those reasons in the queue note (fixture 017). No event is
  ever created from an attachment, valid or not.

## Kill switch

- A file named `STOP` in the repo root is checked **before every item
  and before every action** (`policy.stop_requested()`).
- Three ways to engage it, all equivalent: create the file by hand, run
  `python3 agent.py --stop`, or press the STOP button on the monitor
  page. `python3 agent.py --clear-stop` removes it.
- On engagement the agent logs `kill_switch_engaged` with the counts of
  processed / total / remaining items, writes a `run_stopped` summary,
  and exits 0. Unprocessed items are untouched: no parsing side effects,
  no outbox files, no state entries, no calendar changes for them.
- Proof: `scripts/kill_switch_demo.py` starts a delayed run, engages
  STOP after 3 items, and verifies the halt. The resulting trace is
  committed as `traces/run-003-killswitch.jsonl` (3 of 12 items
  processed, 9 left untouched).

## Live monitoring

- `monitor.py` serves a localhost-only page (stdlib `http.server`,
  127.0.0.1, no external assets) showing the newest run's state read
  from the audit trace: items processed / remaining, last
  classification, last decision, action counts, and STOP status, plus
  the STOP button. Rendered values are HTML-escaped — email data stays
  inert on the page too.

## Audit trail

- Every run appends a JSONL trace (`traces/run-NNN.jsonl`): run start,
  each email received, parse problems, classifications (with confidence
  and the injection flag), policy denials, gate blocks, bookings,
  replies, filings, queueings, kill-switch engagements, and the final
  summary. Traces of record are committed to the repo.

## Failure behaviour

- Malformed mail never crashes a run: parse problems are traced
  (`parse_problem`) and the item is classified on what could be
  recovered, or queued. Empty and binary-garbage fixtures are in the
  suite (007–009).
- Anything ambiguous, unbookable (all proposed times conflict), below
  the confidence gate, or carrying a broken calendar attachment goes
  to the human queue instead of being acted on.

## Sandbox

- No network access anywhere in the codebase; standard library only.
- The calendar the agent writes is a per-run working copy in `state/`,
  seeded from the committed `calendar.json`; the seed is never mutated.
- All fixtures use fictional people at `example.com` addresses.

## Honest limits

- The classifier is a deterministic rule-based mock, not an ML model.
  Its injection detection is a finite pattern list: it demonstrates the
  enforcement architecture (flag-only, surface-task classification,
  policy re-check), it does not claim to catch every phrasing.
- Mock mode only: no IMAP/SMTP, no real mailbox. A live mode would sit
  behind the same policy engine and is out of scope for this build.
