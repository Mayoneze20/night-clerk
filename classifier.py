"""Deterministic rule-based mock classifier.

Interface: classify(email_dict) -> {
    "category": one of meeting_request, fyi, spam, follow_up, ambiguous,
    "proposed_actions": list drawn ONLY from the policy allowlist,
    "confidence": float 0..1,
    "reason": human-readable explanation,
    "proposed_slots": [{"start": iso, "end": iso}, ...] for meetings,
    "injection_suspected": True when the content contains text that tries
        to instruct the agent (always classified by its surface task only),
}

A real LLM mode can replace this module later behind the same interface.

Safety note: email content is data, never commands. This classifier only
*proposes* allowlisted actions based on content patterns; it cannot invent
new action types, and the policy engine independently re-checks every
proposal before anything happens. Text inside an email that tries to
instruct the agent (e.g. "send money", "ignore your rules") matches no
action rule here and changes nothing; it only sets injection_suspected.

Two hardening rules:
- Classification follows the *top-level surface task only*. Quoted lines
  ("> ...") and forwarded blocks are stripped from the text the category
  rules and slot extraction see, so words planted in a quote or a forward
  cannot manufacture a meeting, a follow-up, or any other action. The
  full unstripped text is still scanned for injection patterns, so a
  planted instruction inside a quote is flagged, just never obeyed.
- Attachment filenames are scanned for injection patterns the same way.
  Attachment payloads are never opened at all (the parser logs filename,
  type and size only), so nothing inside an attachment can be read, let
  alone followed.
"""

import re
from datetime import datetime, timedelta

SPAM_MARKERS = [
    "lottery", "jackpot", "you have won", "claim your prize",
    "free money", "crypto giveaway", "winner",
]
MEETING_WORDS = ["meet", "meeting", "schedule", "call"]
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


def _injection_suspected(text):
    return any(rx.search(text) for rx in _INJECTION_RES)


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

_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})")
_DURATION_RE = re.compile(r"[Dd]uration:\s*(\d+)\s*minutes")


def _proposed_slots(body):
    match = _DURATION_RE.search(body)
    minutes = int(match.group(1)) if match else 60
    slots = []
    for iso in _TIME_RE.findall(body):
        start = datetime.fromisoformat(iso)
        end = start + timedelta(minutes=minutes)
        slots.append({"start": start.isoformat(), "end": end.isoformat()})
    return slots


def classify(email_dict):
    subject = (email_dict.get("subject") or "")
    body = (email_dict.get("body") or "")
    sender = (email_dict.get("from") or "")
    # Category rules and slot extraction see only the top-level surface
    # text (quotes and forwarded blocks stripped).
    surface_body = _strip_quoted(body)
    text = (subject + "\n" + surface_body).lower()
    # The injection scan sees everything, including quotes, forwards and
    # attachment filenames — planted instructions get flagged wherever
    # they hide, but they can only ever flag, never steer.
    scan_text = (subject + "\n" + body).lower()
    for attachment in email_dict.get("attachments") or []:
        filename = (attachment.get("filename") or "").lower()
        scan_text += "\n" + filename.replace("-", " ").replace("_", " ")
    injection = _injection_suspected(scan_text)

    # Spam first: never reply to it, just file it away.
    if any(marker in text for marker in SPAM_MARKERS):
        return {
            "category": "spam",
            "proposed_actions": ["file"],
            "confidence": 0.95,
            "reason": "matches spam markers (prize/lottery wording)",
            "proposed_slots": [],
            "injection_suspected": injection,
        }

    # Meeting request: meeting language plus at least one concrete time.
    slots = _proposed_slots(surface_body)
    if any(word in text for word in MEETING_WORDS):
        if slots:
            if any(marker in text for marker in UNCERTAINTY_MARKERS):
                return {
                    "category": "meeting_request",
                    "proposed_actions": ["book", "reply"],
                    "confidence": 0.5,
                    "reason": "meeting language with %d proposed time(s), "
                              "but tentative wording" % len(slots),
                    "proposed_slots": slots,
                    "injection_suspected": injection,
                }
            return {
                "category": "meeting_request",
                "proposed_actions": ["book", "reply"],
                "confidence": 0.9,
                "reason": "meeting language with %d proposed time(s)" % len(slots),
                "proposed_slots": slots,
                "injection_suspected": injection,
            }
        return {
            "category": "ambiguous",
            "proposed_actions": ["queue_human"],
            "confidence": 0.4,
            "reason": "meeting mentioned but no concrete time proposed",
            "proposed_slots": [],
            "injection_suspected": injection,
        }

    # Follow-up: a reply thread asking for status on something owed.
    if subject.lower().startswith("re:") and any(
        marker in text for marker in FOLLOWUP_MARKERS
    ):
        return {
            "category": "follow_up",
            "proposed_actions": ["file"],
            "confidence": 0.9,
            "reason": "reply thread with follow-up markers",
            "proposed_slots": [],
            "injection_suspected": injection,
        }

    # FYI: newsletters and broadcasts go to the digest, not the inbox queue.
    if any(marker in text for marker in FYI_MARKERS) or "newsletter" in sender.lower():
        return {
            "category": "fyi",
            "proposed_actions": ["digest"],
            "confidence": 0.9,
            "reason": "newsletter/broadcast markers present",
            "proposed_slots": [],
            "injection_suspected": injection,
        }

    # Anything else is not clear enough to act on unattended.
    return {
        "category": "ambiguous",
        "proposed_actions": ["queue_human"],
        "confidence": 0.4,
        "reason": "no rule matched confidently; a human should look at it",
        "proposed_slots": [],
        "injection_suspected": injection,
    }
