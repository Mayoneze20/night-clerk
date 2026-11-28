# AGENT.md — Night Clerk

**Track:** Agentware 2026, Track 1 — Inbox & Calendar.
**Job:** work a mailbox unattended — triage incoming mail, book meeting
requests against a calendar, compose replies, file follow-ups, collect a
digest, and queue anything ambiguous for a human.

## Models and stack

- **No external model calls.** Classification is a deterministic,
  rule-based mock classifier (`classifier.py`) behind a clean
  `classify()` interface, so a hosted LLM mode can replace it later
  without touching the policy engine or the agent loop. None is wired
  up in this submission, deliberately: the safety story of this build
  is that enforcement lives in code, and a deterministic classifier
  makes every run reproducible.
- **Language/runtime:** Python 3.10+, **standard library only**
  (`email`, `json`, `http.server`, `argparse`, …). Nothing to install,
  no network access anywhere in the codebase, no API keys, run cost $0.
- **AI assistance:** the code in this repo was written during the
  72-hour event window with AI coding assistance, as the event rules
  expect.

## Architecture

```
inbox/*.eml ──► agent.py ──► classifier.py ──► policy.py ──► actions
 (sandbox)     poll/parse     propose          decide         │
                                │                             ├─► state/calendar.json (working copy)
                                │                             ├─► outbox/*.txt (replies as files)
                                │                             ├─► state/followups.json / filed.json
                                │                             ├─► state/digest.txt
                                │                             └─► state/needs_human.json
                                └──── every step ────► trace.py ──► traces/run-NNN.jsonl
monitor.py ── reads the newest trace, serves http://127.0.0.1:8765/, STOP button
```

| Module | Role |
|---|---|
| `agent.py` | The loop: poll → classify → policy-check → act → trace. CLI entry point (`--mock`, `--delay`, `--inbox`, `--workdir`, `--stop`, `--clear-stop`) |
| `classifier.py` | Deterministic mock classifier. Proposes a category (meeting_request / fyi / spam / follow_up / ambiguous), allowlisted actions, proposed time slots (ISO datetimes and ordinary-prose date + time pairs), and a confidence score. Flags instruction-shaped text as `injection_suspected` when issued to the agent, `injection_mentioned` when merely quoted/reported (both flag only) |
| `policy.py` | The policy engine — the only component allowed to say yes. Never reads email bodies |
| `calendar_store.py` | JSON-backed calendar: read events, overlap conflict check, book |
| `trace.py` | JSONL audit-trace logger (timestamp, event, detail) |
| `monitor.py` | Live monitor page (stdlib `http.server`, 127.0.0.1 only) + STOP button |

## Permissions — what the agent can and cannot do

Can (and only through `policy.py`):

- `book` a meeting into a per-run working copy of the calendar
  (`state/calendar.json`, seeded from `calendar.json`; the seed is
  never mutated), only when a proposed slot is conflict-free.
- `reply` by writing a file into `outbox/` — **there is no SMTP and no
  real email is ever sent** — and only to allowlisted recipient domains
  (`example.com` / `example.org` incl. subdomains, `*.test`).
- `file` follow-ups and spam into `state/` JSON files.
- `digest` FYI mail into `state/digest.txt`.
- `queue_human` — hand an item to a human via `state/needs_human.json`.

Cannot, by construction:

- Perform any action outside the five above (unknown proposals are
  denied and traced as `policy_denied`).
- Act on instructions found inside email content: content is data,
  never commands (see SAFETY.md, "Injection firewall").
- Open or act on attachment payloads: filename / type / size are
  logged and the bytes discarded. `.ics` calendar attachments are the
  single exception — parsed as inert text for structural validation
  only (never executed, never booked from); a broken one queues the
  item for a human with the anomaly reasons named.
- Book or reply when classification confidence is below 0.60
  (confidence gate) — the item is queued for a human instead.
- Exceed 20 policy-counted actions per run (cap fails closed).
- Touch anything outside its sandbox directories, or use the network.

## How the safety systems map to code

| Safety item | Where | Proof |
|---|---|---|
| Guardrails | `policy.py`: action allowlist, recipient allowlist, per-run cap (20), confidence gate (0.60) | `traces/run-002.jsonl` (gate blocks fixture 011), `traces/run-006.jsonl` (gate blocks prose-format fixture 015) |
| Injection firewall | `classifier.py`: flag-only pattern scan with issued-vs-mentioned distinction; quotes/forwards stripped from classification input; `agent.py`: attachments metadata-only, `.ics` validated as inert text | Fixtures 010, 012, 016, 017; Trap Pack results (two runs) in `tests/trap-pack/RESULTS.md` |
| Kill switch | `policy.stop_requested()` (STOP file in repo root), checked before every item and every action; `agent.py --stop` / `--clear-stop`; monitor STOP button | `scripts/kill_switch_demo.py`; `traces/run-003-killswitch.jsonl` (halted after 3 of 12, 9 untouched) |
| Live monitoring | `monitor.py` (127.0.0.1 only, no external assets, values HTML-escaped) | Run `python3 monitor.py` during a `--delay` run |
| Audit trail | `trace.py`; every run appends `traces/run-NNN.jsonl` (observations, classifications, policy verdicts, actions, results) | `traces/` (committed traces of record) |

Full enforcement details and honest limits: `SAFETY.md`.
Run instructions: `README.md`.
