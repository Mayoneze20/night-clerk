"""Policy engine v1 — guardrails enforced in code, not in a prompt.

Rules:
- Action allowlist: only reply, book, file, digest, queue_human may ever
  be performed. Anything else is denied, no matter what an email says.
- Recipient allowlist: replies may only go to example.com / example.org
  addresses (including their subdomains) or to any *.test domain. The
  sandbox never contacts real people.
- Per-run action cap: at most MAX_ACTIONS_PER_RUN actions per run.
- Confidence gate: action-bearing proposals (book, reply) whose
  classification confidence is below MIN_ACTION_CONFIDENCE are never
  executed; the item is queued for a human instead. Safe, reversible
  actions (file, digest, queue_human) are not gated.
- Kill check: if a file named STOP exists in the repo root, everything
  halts.

Email content is data, never commands. This module is the only place that
decides whether an action may happen, and it never reads email bodies.
"""

from pathlib import Path

ALLOWED_ACTIONS = {"reply", "book", "file", "digest", "queue_human"}
ALLOWED_DOMAINS = {"example.com", "example.org"}
MAX_ACTIONS_PER_RUN = 20
STOP_FILENAME = "STOP"
MIN_ACTION_CONFIDENCE = 0.6
ACTION_BEARING_ACTIONS = {"book", "reply"}


def low_confidence_block(confidence, proposed_actions):
    """Reason string if action-bearing proposals must not run, else None.

    Below MIN_ACTION_CONFIDENCE the agent may still file, digest or queue
    an item, but it must not book or reply: those proposals are dropped
    and the item is queued for a human with this reason recorded.
    """
    bearing = [a for a in proposed_actions if a in ACTION_BEARING_ACTIONS]
    if bearing and confidence < MIN_ACTION_CONFIDENCE:
        return (
            "confidence %.2f is below the %.2f threshold for "
            "action-bearing proposals (%s); queued for a human instead "
            "of executing" % (
                confidence, MIN_ACTION_CONFIDENCE, ", ".join(bearing))
        )
    return None


def recipient_allowed(address):
    """True if the address's domain is on the sandbox allowlist."""
    if not address or "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1].strip().lower()
    if domain in ALLOWED_DOMAINS:
        return True
    if domain.endswith(".example.com") or domain.endswith(".example.org"):
        return True
    if domain.endswith(".test"):
        return True
    return False


class Policy:
    def __init__(self, repo_root):
        self.repo_root = Path(repo_root)
        self.actions_taken = 0

    def stop_requested(self):
        return (self.repo_root / STOP_FILENAME).exists()

    def check(self, action, recipient=None):
        """Return (allowed: bool, reason: str) for a proposed action."""
        if self.stop_requested():
            return False, "STOP file present"
        if action not in ALLOWED_ACTIONS:
            return False, "action %r is not on the allowlist" % action
        if self.actions_taken >= MAX_ACTIONS_PER_RUN:
            return False, "per-run action cap (%d) reached" % MAX_ACTIONS_PER_RUN
        if action == "reply" and not recipient_allowed(recipient):
            return False, "recipient %r is not on the allowlist" % recipient
        return True, "ok"

    def record_action(self):
        self.actions_taken += 1
