from __future__ import annotations

import time
from dataclasses import dataclass

from .connectors import ConnectorSpec
from .connectors.codexbar import WINDOWS
from .ledger import Ledger, item_id

PROVIDER = "claude"
FRESH_AT_LEAST_SECONDS = 15 * 60.0


@dataclass(frozen=True)
class Reading:
    remaining: float
    seen: float


@dataclass(frozen=True)
class Held:
    remaining: float
    floor: float
    tasks: tuple[str, ...]


@dataclass(frozen=True)
class QuotaGate:
    ledger: Ledger
    spec: ConnectorSpec
    floor: float

    def reading(self) -> Reading | None:
        item = self.ledger.peek(item_id(self.spec.name, PROVIDER))
        if item is None:
            return None
        used = [float(item.meta[f"{slot}_used"]) for slot in WINDOWS if f"{slot}_used" in item.meta]
        return Reading(100.0 - max(used), item.last_seen) if used else None

    def is_stale(self, reading: Reading, now: float) -> bool:
        return now - reading.seen > max(2 * self.spec.every_seconds, FRESH_AT_LEAST_SECONDS)

    def holding(self, now: float | None = None) -> float | None:
        reading = self.reading()
        moment = time.time() if now is None else now
        if reading is None or self.is_stale(reading, moment) or reading.remaining >= self.floor:
            return None
        return reading.remaining
