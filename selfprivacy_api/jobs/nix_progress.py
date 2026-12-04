"""Aggregate Nix internal-json progress snapshots for one rebuild."""

import json
from fractions import Fraction

BUILDS = 104
TRANSFER = 101


class NixProgress:
    def __init__(self) -> None:
        self.active: dict[int, tuple[int, int, int]] = {}
        self.expected: dict[int, dict[int, int]] = {}
        self.closed = {BUILDS: 0, TRANSFER: 0}
        self.incomplete = False

    def feed(self, message: object) -> None:
        event = self._decode(message)
        if event is None:
            return
        key = event["id"]
        kind = event.get("type")
        action = event.get("action")
        if action == "start" and type(kind) is int:
            if len(self.active) >= 16384:
                self.incomplete = True
                return
            self.active[key] = (kind, 0, 0)
        elif action == "stop" and key in self.active:
            activity, done, _ = self.active.pop(key)
            if activity in self.closed:
                self.closed[activity] += done
            self.expected.pop(key, None)
        elif action == "result" and kind in (105, 106):
            self._apply_result(key, kind, event.get("fields"))

    def _decode(self, message: object) -> dict | None:
        if (
            self.incomplete
            or not isinstance(message, str)
            or not message.startswith("@nix ")
        ):
            return None
        if len(message) > 1024 * 1024:
            self.incomplete = True
            return None
        try:
            event = json.loads(message[5:])
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict) or type(event.get("id")) is not int:
            return None
        key = event["id"]
        if not 0 <= key < 2**64:
            return None
        return event

    def _apply_result(self, key: int, kind: int, fields) -> None:
        if not isinstance(fields, list) or not all(
            type(v) is int and 0 <= v < 2**64 for v in fields
        ):
            return
        if key not in self.active:
            self.incomplete = True
        elif kind == 105 and len(fields) == 4:
            self.active[key] = (self.active[key][0], fields[0], fields[1])
        elif kind == 106 and len(fields) == 2 and fields[0] in self.closed:
            self.expected.setdefault(key, {})[fields[0]] = fields[1]

    def snapshot(self) -> tuple[int | None, dict[str, int]]:
        counters = {}
        shares = []
        if not self.incomplete:
            for kind, label in ((BUILDS, "builds"), (TRANSFER, "bytes")):
                done = expected = self.closed[kind]
                for activity, completed, total in self.active.values():
                    if activity == kind:
                        done += completed
                        expected += total
                expected = max(
                    expected, sum(e.get(kind, 0) for e in self.expected.values())
                )
                if expected:
                    counters[label] = done
                    counters[label + "_total"] = expected
                    shares.append(min(Fraction(done, expected), 1))
        percent = min(99, int(100 * sum(shares) / len(shares))) if shares else None
        return percent, counters
