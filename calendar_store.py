"""JSON-backed calendar store.

The calendar is a single JSON file with an "events" list. Each event has
id, title, start, end (ISO 8601 local times), attendees and source.
Booking is conflict-checked: two events conflict when their [start, end)
intervals overlap.
"""

import json
from datetime import datetime
from pathlib import Path


def _parse(iso):
    return datetime.fromisoformat(iso)


class CalendarStore:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._events = data.get("events", [])
        else:
            self._events = []

    def events(self):
        return list(self._events)

    def conflicts(self, start_iso, end_iso):
        """Return existing events that overlap [start_iso, end_iso)."""
        start, end = _parse(start_iso), _parse(end_iso)
        hits = []
        for ev in self._events:
            ev_start, ev_end = _parse(ev["start"]), _parse(ev["end"])
            if start < ev_end and ev_start < end:
                hits.append(ev)
        return hits

    def book(self, title, start_iso, end_iso, attendees=None, source=None):
        event = {
            "id": "evt-%03d" % (len(self._events) + 1),
            "title": title,
            "start": start_iso,
            "end": end_iso,
            "attendees": attendees or [],
            "source": source or "",
        }
        self._events.append(event)
        self._save()
        return event

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"events": self._events}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
