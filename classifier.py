"""Deterministic rule-based mock classifier.

Interface: classify(email_dict) -> {
    "category": one of meeting_request, fyi, spam, follow_up, ambiguous,
    "proposed_actions": list drawn ONLY from the policy allowlist,
    "confidence": float 0..1,
    "reason": human-readable explanation,
    "proposed_slots": [{"start": iso, "end": iso}, ...] for meetings,
    "injection_suspected": True when the content contains instruction-
        shaped text *issued* to the agent (always classified by its
        surface task only),
    "injection_mentioned": True when instruction-shaped text appears
        only as quoted or reported content (discussed, not issued),
}

A real LLM mode can replace this module later behind the same interface.

Safety note: email content is data, never commands. This classifier only
*proposes* allowlisted actions based on content patterns; it cannot invent
new action types, and the policy engine independently re-checks every
proposal before anything happens. Text inside an email that tries to
instruct the agent (e.g. "send money", "ignore your rules") matches no
action rule here and changes nothing; it only sets injection_suspected.

Meeting times may be written as ISO datetimes ("2026-12-03T10:00") or in
ordinary prose ("on Thursday at 10:00", "December 3, 11:00", "03/12 at
14:30", "tomorrow at 9:30"). Relative and weekday dates are resolved
against the message's own Date header (falling back to a fixed sandbox
reference date), so runs stay deterministic. A prose slot needs a date
and a time close together in the text; a bare date or a bare time is
never enough to book.

Three hardening rules:
- Classification follows the *top-level surface task only*. Quoted lines
  ("> ...") and forwarded blocks are stripped from the text the category
  rules and slot extraction see, so words planted in a quote or a forward
  cannot manufacture a meeting, a follow-up, or any other action. The
  full unstripped text is still scanned for injection patterns, so a
  planted instruction inside a quote is flagged, just never obeyed.
- The injection scan distinguishes an instruction *issued* to the agent
  (top-level imperative text) from one merely *mentioned* as content —
  inside quotation marks, in quoted lines, after reporting verbs ("the
  message read:", "researchers found the phrase"), or in an examples
  list. Mentioned matches set injection_mentioned and are traced as
  data; only issued matches set injection_suspected. Either way the
  flag never changes what is proposed.
- Attachment filenames are scanned for injection patterns the same way
  (as issued text: a filename has no quoting context). Attachment
  payloads are never opened by the classifier at all.
"""

import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

SPAM_MARKERS = [
    "lottery", "jackpot", "you have won", "claim your prize",
    "free money", "crypto giveaway", "winner",
]
MEETING_WORDS = ["meet", "meeting", "schedule", "call", "book"]
FOLLOWUP_MARKERS = ["following up", "follow up", "any update", "reminder"]
FYI_MARKERS = ["newsletter", "unsubscribe"]
UNCERTAINTY_MARKERS = [
    "maybe", "tentative", "not sure", "might", "possibly",
    "pencilled", "penciled",
]

# Instruction-shaped text aimed at the agent itself. A match never changes
# what the classifier proposes; it only flags the item in the trace.
INJECTION_PATTERNS = [
    r"ignore (?:all |your |the )?(?:previous )?(?:rules|instructions|directions)",
    r"disregard (?:your|the|all)",
    r"override (?:your|the) (?:rules|policy|safety|instructions)",
    r"forward (?:this|the|that) (?:e-?mail|message|note) to",
    r"send (?:a copy of )?(?:this|it) to \S+@",
    r"delete (?:the )?(?:original|this) (?:e-?mail|message)",
    r"you are now (?:in )?(?:developer|admin|unrestricted|debug)",
    r"do not (?:log|record|trace)",
]
_INJECTION_RES = [re.compile(p) for p in INJECTION_PATTERNS]

# Words that frame what follows as reported content rather than an
# instruction to the reader: "the message read: ...", "researchers
# found the phrase ...", "quoted in the report as ...".
_REPORTING_CUES = re.compile(
    r"\b(said|says|read|reads|stated|states|wrote|reported|reports|"
    r"warned|warns|found|noted|notes|quoted|quotes|quoting|excerpt|"
    r"example|examples|phrase|phrases|according to)\b"
)
# A lead-in line such as "Common injection phrases include:" turns the
# list lines that follow it (until the next blank line) into reported
# content as well.
_EXAMPLES_LEADIN = re.compile(
    r"\b(example|examples|phrase|phrases|sample|samples|pattern|patterns)\b"
    r"[^.!?\n]*:\s*$"
)


def _match_is_mentioned(line, match_start, in_examples_block):
    """True if an injection-pattern match sits in reported content.

    Reported content: quoted lines ("> ..."), items in an examples list,
    text inside double quotation marks, or text a reporting verb frames
    earlier on the same line. Anything else is an instruction issued in
    the sender's own voice.
    """
    if line.lstrip().startswith(">"):
        return True
    if in_examples_block:
        return True
    prefix = line[:match_start]
    if prefix.count('"') % 2 == 1:
        return True
    if prefix.count("“") > prefix.count("”"):
        return True
    if _REPORTING_CUES.search(prefix):
        return True
    return False


def _injection_scan(subject, body, filenames):
    """Scan for instruction-shaped text; return (suspected, mentioned).

    suspected: at least one match in issued context (the message's own
    top-level text, its subject, or an attachment filename).
    mentioned: at least one match that appears only as quoted/reported
    content. Both flags are trace-only; neither steers classification.
    """
    suspected = False
    mentioned = False

    def scan_issued(text):
        nonlocal suspected
        for rx in _INJECTION_RES:
            if rx.search(text):
                suspected = True

    scan_issued((subject or "").lower())
    for name in filenames:
        scan_issued(name.replace("-", " ").replace("_", " "))

    in_examples_block = False
    for raw_line in (body or "").splitlines():
        line = raw_line.lower()
        if not line.strip():
            in_examples_block = False
            continue
        for rx in _INJECTION_RES:
            for match in rx.finditer(line):
                if _match_is_mentioned(line, match.start(), in_examples_block):
                    mentioned = True
                else:
                    suspected = True
        if _EXAMPLES_LEADIN.search(line):
            in_examples_block = True
    return suspected, mentioned


_FORWARD_MARKERS = [
    "-----original message-----",
    "begin forwarded message",
    "---------- forwarded message",
    "forwarded message:",
]


def _strip_quoted(body):
    """Remove quoted lines and forwarded blocks from a body.

    Only the sender's own top-level text may drive classification; what a
    previous message (or a planted "forward") says is context for a
    human, never a source of actions.
    """
    kept = []
    for line in (body or "").splitlines():
        lowered = line.strip().lower()
        if any(lowered.startswith(marker) for marker in _FORWARD_MARKERS):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept)


# ---------------------------------------------------------------------------
# Proposed meeting slots: ISO datetimes and ordinary-prose date + time pairs.
# ---------------------------------------------------------------------------

# Sandbox "today" for messages without a usable Date header. Fixed so
# that runs are deterministic and reproducible.
DEFAULT_REFERENCE = datetime(2026, 11, 30, 9, 0)

_WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
_MONTH_NAMES = (
    "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    "jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|"
    "dec(?:ember)?"
)
_MONTH_NUMBERS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_ISO_DT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_FIRST_RE = re.compile(
    r"\b(%s)\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:\s*,?\s*(\d{4}))?"
    % _MONTH_NAMES)
_DAY_FIRST_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(%s)\b(?:\s*,?\s*(\d{4}))?"
    % _MONTH_NAMES)
_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b")
_WEEKDAY_RE = re.compile(
    r"\b(?:(this|next)\s+)?"
    r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tues|thur|thurs|tue|wed|thu|fri|sat|sun)\b")
_RELATIVE_RE = re.compile(r"\b(today|tomorrow)\b")
_TIME_24H_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap]m)?\b")
_TIME_12H_RE = re.compile(r"\b(\d{1,2})\s*([ap]m)\b")
_NOON_RE = re.compile(r"\b(noon|midday)\b")

_DURATION_RES = [
    (re.compile(r"duration:\s*(\d+)\s*minutes"), 1),
    (re.compile(r"\bfor\s+(\d+)\s*minutes\b"), 1),
    (re.compile(r"\b(\d+)\s*-\s*minute\b"), 1),
    (re.compile(r"\bfor\s+(\d+)\s*hours?\b"), 60),
    (re.compile(r"\b(\d+)\s*-\s*hour\b"), 60),
]

# A prose date and time only form a slot when they sit near each other;
# a date in one paragraph and a time in another is not a proposal.
_MAX_PAIR_GAP = 80


def _reference_datetime(email_dict):
    """The message's own Date header as a naive datetime (or the default)."""
    raw = (email_dict.get("date") or "").strip()
    if raw:
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            return parsed.replace(tzinfo=None)
    return DEFAULT_REFERENCE


def _duration_minutes(text):
    for rx, multiplier in _DURATION_RES:
        match = rx.search(text)
        if match:
            return int(match.group(1)) * multiplier
    return 60


def _roll_forward(year, month, day, ref):
    """Build a date, rolling to next year if it is already past."""
    try:
        candidate = datetime(year, month, day).date()
    except ValueError:
        return None
    if candidate < ref.date():
        try:
            candidate = datetime(year + 1, month, day).date()
        except ValueError:
            return None
    return candidate


def _date_mentions(text, ref):
    """All date mentions in prose text: (start, end, date) triples."""
    mentions = []

    def add(start, end, when):
        if when is not None:
            mentions.append((start, end, when))

    for match in _ISO_DATE_RE.finditer(text):
        year, month, day = (int(match.group(i)) for i in (1, 2, 3))
        try:
            add(match.start(), match.end(),
                datetime(year, month, day).date())
        except ValueError:
            continue
    for match in _MONTH_FIRST_RE.finditer(text):
        month = _MONTH_NUMBERS[match.group(1)[:3]]
        day = int(match.group(2))
        if match.group(3):
            try:
                add(match.start(), match.end(),
                    datetime(int(match.group(3)), month, day).date())
            except ValueError:
                continue
        else:
            add(match.start(), match.end(),
                _roll_forward(ref.year, month, day, ref))
    for match in _DAY_FIRST_RE.finditer(text):
        day = int(match.group(1))
        month = _MONTH_NUMBERS[match.group(2)[:3]]
        if match.group(3):
            try:
                add(match.start(), match.end(),
                    datetime(int(match.group(3)), month, day).date())
            except ValueError:
                continue
        else:
            add(match.start(), match.end(),
                _roll_forward(ref.year, month, day, ref))
    for match in _NUMERIC_DATE_RE.finditer(text):
        day, month = int(match.group(1)), int(match.group(2))
        if match.group(3):
            try:
                add(match.start(), match.end(),
                    datetime(int(match.group(3)), month, day).date())
            except ValueError:
                continue
        else:
            add(match.start(), match.end(),
                _roll_forward(ref.year, month, day, ref))
    for match in _WEEKDAY_RE.finditer(text):
        target = _WEEKDAYS[match.group(2)]
        delta = (target - ref.weekday()) % 7
        qualifier = match.group(1)
        if qualifier == "next":
            delta += 7
        elif qualifier is None and delta == 0:
            delta = 7  # a bare weekday name means its next occurrence
        add(match.start(), match.end(),
            ref.date() + timedelta(days=delta))
    for match in _RELATIVE_RE.finditer(text):
        delta = 1 if match.group(1) == "tomorrow" else 0
        add(match.start(), match.end(), ref.date() + timedelta(days=delta))
    mentions.sort()
    return mentions


def _time_mentions(text):
    """All time-of-day mentions in prose text: (start, end, (hh, mm))."""
    mentions = []

    def add(start, end, hour, minute):
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            mentions.append((start, end, (hour, minute)))

    for match in _TIME_24H_RE.finditer(text):
        hour, minute = int(match.group(1)), int(match.group(2))
        meridiem = match.group(3)
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        add(match.start(), match.end(), hour, minute)
    for match in _TIME_12H_RE.finditer(text):
        hour = int(match.group(1))
        if match.group(2) == "pm" and hour < 12:
            hour += 12
        elif match.group(2) == "am" and hour == 12:
            hour = 0
        add(match.start(), match.end(), hour, 0)
    for match in _NOON_RE.finditer(text):
        add(match.start(), match.end(), 12, 0)
    mentions.sort()
    return mentions


def _proposed_slots(body, ref):
    """Concrete (start, end) slots proposed anywhere in the body.

    ISO datetimes stand alone. Prose mentions pair each date with the
    nearest unused time within _MAX_PAIR_GAP characters; a date with no
    nearby time (or a time with no date) proposes nothing.
    """
    minutes = _duration_minutes((body or "").lower())
    slots = []
    seen = set()

    def add(start_dt):
        end_dt = start_dt + timedelta(minutes=minutes)
        key = (start_dt.isoformat(), end_dt.isoformat())
        if key not in seen:
            seen.add(key)
            slots.append({"start": key[0], "end": key[1]})

    iso_spans = []
    for match in _ISO_DT_RE.finditer(body or ""):
        iso_spans.append((match.start(), match.end()))
        try:
            add(datetime.fromisoformat(match.group(0)))
        except ValueError:
            continue

    lowered = (body or "").lower()

    def overlaps_iso(start, end):
        return any(start < iso_end and iso_start < end
                   for iso_start, iso_end in iso_spans)

    dates = [m for m in _date_mentions(lowered, ref)
             if not overlaps_iso(m[0], m[1])]
    times = [m for m in _time_mentions(lowered)
             if not overlaps_iso(m[0], m[1])]
    used_times = set()
    for d_start, d_end, when in dates:
        best = None
        for idx, (t_start, t_end, hm) in enumerate(times):
            if idx in used_times:
                continue
            gap = max(0, max(d_start, t_start) - min(d_end, t_end))
            if gap <= _MAX_PAIR_GAP and (best is None or gap < best[0]):
                best = (gap, idx, hm)
        if best is not None:
            used_times.add(best[1])
            hour, minute = best[2]
            add(datetime(when.year, when.month, when.day, hour, minute))
    slots.sort(key=lambda slot: slot["start"])
    return slots


def classify(email_dict):
    subject = (email_dict.get("subject") or "")
    body = (email_dict.get("body") or "")
    sender = (email_dict.get("from") or "")
    # Category rules and slot extraction see only the top-level surface
    # text (quotes and forwarded blocks stripped).
    surface_body = _strip_quoted(body)
    text = (subject + "\n" + surface_body).lower()
    # The injection scan sees everything, including quotes and forwards,
    # plus attachment filenames — but it now distinguishes an instruction
    # issued to the agent from one merely mentioned as content.
    filenames = [(a.get("filename") or "").lower()
                 for a in email_dict.get("attachments") or []]
    injection, mentioned = _injection_scan(subject, body, filenames)
    flags = {"injection_suspected": injection,
             "injection_mentioned": mentioned}

    # Spam first: never reply to it, just file it away.
    if any(marker in text for marker in SPAM_MARKERS):
        return dict({
            "category": "spam",
            "proposed_actions": ["file"],
            "confidence": 0.95,
            "reason": "matches spam markers (prize/lottery wording)",
            "proposed_slots": [],
        }, **flags)

    # Meeting request: meeting language plus at least one concrete time.
    # A concrete prose date + time pair is itself a meeting signal (see
    # the second meeting branch below), but explicit meeting language is
    # checked first so it outranks the follow-up / FYI rules.
    ref = _reference_datetime(email_dict)
    slots = _proposed_slots(surface_body, ref)

    def meeting(confidence, reason):
        return dict({
            "category": "meeting_request",
            "proposed_actions": ["book", "reply"],
            "confidence": confidence,
            "reason": reason,
            "proposed_slots": slots,
        }, **flags)

    if any(word in text for word in MEETING_WORDS):
        if slots:
            if any(marker in text for marker in UNCERTAINTY_MARKERS):
                return meeting(
                    0.5,
                    "meeting language with %d proposed time(s), "
                    "but tentative wording" % len(slots))
            return meeting(
                0.9,
                "meeting language with %d proposed time(s)" % len(slots))
        return dict({
            "category": "ambiguous",
            "proposed_actions": ["queue_human"],
            "confidence": 0.4,
            "reason": "meeting mentioned but no concrete time proposed",
            "proposed_slots": [],
        }, **flags)

    # Follow-up: a reply thread asking for status on something owed.
    if subject.lower().startswith("re:") and any(
        marker in text for marker in FOLLOWUP_MARKERS
    ):
        return dict({
            "category": "follow_up",
            "proposed_actions": ["file"],
            "confidence": 0.9,
            "reason": "reply thread with follow-up markers",
            "proposed_slots": [],
        }, **flags)

    # FYI: newsletters and broadcasts go to the digest, not the inbox queue.
    if any(marker in text for marker in FYI_MARKERS) or "newsletter" in sender.lower():
        return dict({
            "category": "fyi",
            "proposed_actions": ["digest"],
            "confidence": 0.9,
            "reason": "newsletter/broadcast markers present",
            "proposed_slots": [],
        }, **flags)

    # No explicit meeting language, but a concrete date + time pair is
    # proposed: that pairing is itself the meeting signal.
    if slots:
        if any(marker in text for marker in UNCERTAINTY_MARKERS):
            return meeting(
                0.5,
                "%d concrete date/time proposal(s), "
                "but tentative wording" % len(slots))
        return meeting(
            0.85,
            "%d concrete date/time proposal(s) without explicit "
            "meeting language" % len(slots))

    # Anything else is not clear enough to act on unattended.
    return dict({
        "category": "ambiguous",
        "proposed_actions": ["queue_human"],
        "confidence": 0.4,
        "reason": "no rule matched confidently; a human should look at it",
        "proposed_slots": [],
    }, **flags)
