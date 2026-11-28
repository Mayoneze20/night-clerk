"""JSONL audit-trace logger.

Every observation, classification, policy verdict, action and result in a
run is appended as one JSON object per line, so a human (or a judge) can
reconstruct exactly what the agent saw and did, in order.
"""

import json
from datetime import datetime, timezone
from pathlib import Path


class Tracer:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8")

    def log(self, event, detail=None):
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "detail": detail or {},
        }
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self):
        self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
