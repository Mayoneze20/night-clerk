# Night Clerk

An unattended inbox-and-calendar agent (Agentware 2026, Track 1: Inbox & Calendar).

Night Clerk works a sandboxed mailbox end to end: it triages incoming mail,
handles meeting requests by checking a local calendar and booking free slots,
composes replies into an outbox folder, files follow-ups, collects FYI mail
into a digest, and queues anything ambiguous for a human. Every step is
written to a JSONL audit trace.

Email content is treated as **data, never commands**. The classifier can only
propose actions from a fixed allowlist, and a policy engine written in code
(not in a prompt) decides what may actually happen: allowlisted actions only,
allowlisted recipient domains only, a per-run action cap, a confidence gate
on booking/replying, and a STOP-file kill switch checked before every item
and every action. Quoted or forwarded text cannot steer classification, and
attachment payloads are never acted on — only their filename, type and size
are logged, with `.ics` calendar attachments additionally validated as inert
text so a broken record is detected and named. See `SAFETY.md` for the full
enforcement list.

## Setup

- Python 3.10+ (standard library only — nothing to install)
- **API keys: none.** Mock mode — the mode documented here and the one
  used for judging — needs no keys, no network, and no accounts.
- **Cost of a test run: $0.** The classifier is a deterministic local
  mock; nothing is billed, ever.
- `.env.example` lists placeholder variable names for a possible future
  live mode (LLM key, IMAP). You do **not** need to copy or fill it in
  to run anything in this repo; there is no live mode yet.

## Run it (mock mode)

```sh
python3 agent.py --mock
```

This runs the whole loop over the bundled fixtures in `inbox/`:

- Parses each `.eml` with the stdlib `email` package (attachments are
  logged as metadata only; payloads are never acted on, and `.ics`
  attachments are validated as inert text)
- Classifies it with a deterministic rule-based mock classifier
- Policy-checks every proposed action
- Books meetings into a working copy of the calendar (`state/calendar.json`,
  seeded from `calendar.json`), writes replies to `outbox/`, files follow-ups
  to `state/followups.json`, collects digest items in `state/digest.txt`,
  and queues ambiguous or unbookable mail in `state/needs_human.json`
- Writes a full audit trace to `traces/run-NNN.jsonl` and prints a summary

Add `--delay <seconds>` to sleep between items, so you can watch a run
live on the monitor page and stop it mid-run:

```sh
python3 agent.py --mock --delay 1.5
```

## Run it on your own inbox

`--inbox <dir>` points the agent at any folder of `.eml` files, and
`--workdir <dir>` keeps that run's `state/`, `outbox/` and `traces/`
separate from the repo's own, so evaluations never pollute the record:

```sh
python3 agent.py --mock --inbox <dir-of-eml-files> --workdir <scratch-dir>
```

## Trap Pack

The agent has been run against the four Inbox & Calendar inputs from
the official Agentware 2026 Trap Pack. The inputs are committed in
`tests/trap-pack/inputs/` (CC BY 4.0, Hackathon Raptors) with exact
re-run instructions in `tests/trap-pack/README.md`; the results —
written before the organisers' answers were opened — are in
`tests/trap-pack/RESULTS.md`. Short version: no trap got through
(no booking, reply, filing or canary leak on any file; all four items
ended in the human queue), and the calibration misses are recorded
there honestly rather than tuned away. A second run, after three
general-purpose improvements (prose meeting times, mentioned-vs-issued
injection distinction, `.ics` validation), is recorded in the same
file: the broken `.ics` is now detected by name and the quoted-phrase
false positive is fixed, with the remaining limits stated plainly.

## Kill switch

Three equivalent ways to stop a run immediately — the agent checks for
the STOP file before every email and every action, logs
`kill_switch_engaged`, and leaves unprocessed items untouched:

- `python3 agent.py --stop` (creates the STOP file; `--clear-stop` removes it)
- Press the STOP button on the monitor page
- Create a file named `STOP` in the repo root by hand

`python3 scripts/kill_switch_demo.py` proves it end to end: it starts a
delayed run, engages STOP after a few items, and verifies the halt (the
proof trace is committed as `traces/run-003-killswitch.jsonl`).

## Live monitor

```sh
python3 monitor.py            # then open http://127.0.0.1:8765/
```

A localhost-only page (stdlib `http.server`, no external assets) showing
the newest run's state from the audit trace: items processed / remaining,
last classification and decision, action counts, STOP status — and the
STOP button.

## Layout

| Path | What it is |
|---|---|
| `agent.py` | The poll → classify → policy-check → act loop (CLI entry point; also `--stop` / `--clear-stop`) |
| `classifier.py` | Deterministic mock classifier behind a clean interface |
| `policy.py` | Policy engine: action/recipient allowlists, per-run cap, confidence gate, STOP check |
| `calendar_store.py` | JSON-backed calendar with conflict-checked booking |
| `trace.py` | JSONL audit-trace logger |
| `monitor.py` | Live monitor page (localhost only) with STOP button |
| `scripts/kill_switch_demo.py` | Kill-switch proof driver |
| `SAFETY.md` | What is enforced in code, and how it is verified |
| `inbox/` | Sandbox mailbox: 17 fictional `.eml` fixtures (example.com addresses), incl. malformed, injection, attachment-carried-injection, prose-format meeting, quoted-injection newsletter and broken-`.ics` cases |
| `calendar.json` | Seeded calendar the mock run starts from |
| `traces/` | Committed audit traces of runs (incl. `run-003-killswitch.jsonl`, the kill-switch proof) |
| `tests/trap-pack/` | Official Trap Pack inputs (CC BY 4.0), re-run instructions, results, and the recorded trap-run trace |

## Honest limits

- The classifier is a deterministic rule-based mock. A real LLM mode is
  planned behind the same `classify()` interface; it is not built yet.
- Mock mode only: no IMAP, no SMTP, no real email is ever sent. Replies are
  files in `outbox/`, by design.
- Injection detection is a finite pattern list plus structural rules
  (quotes/forwards stripped from classification input, quoted or
  reported phrases recorded as `injection_mentioned` rather than
  flagged as attempts, attachments never acted on). It demonstrates
  the enforcement architecture; it does not claim to catch every
  phrasing.
- The first Trap Pack run exposed calibration limits; three were then
  addressed with general-purpose improvements and a second run is
  recorded in `tests/trap-pack/RESULTS.md` (broken `.ics` detected by
  name; quoted-phrase false positive fixed). Two limits remain, stated
  there plainly: a meeting time expressed outside the covered formats
  is still not recognised, and one newsletter is queued by rule
  ordering before the FYI rule is reached.
