# core/memory_tracker.py

import json
import os
from datetime import datetime, timedelta, timezone

import pandas as pd

MEMORY_FILE = "live_trading/trade_memory.json"
EXPIRY_HOURS = 48  # forget signal after 2 days


def _to_naive_utc(ts) -> datetime:
    """Normalize datetime/Timestamp/ISO string to naive UTC datetime."""
    dt = pd.to_datetime(ts)
    if dt.tzinfo is not None:
        dt = dt.tz_convert("UTC").tz_localize(None)
    return dt.to_pydatetime()


class MemoryTracker:
    def __init__(self, memory_file: str = MEMORY_FILE, expiry_hours: int = EXPIRY_HOURS):
        self.memory_file = memory_file
        self.expiry_hours = expiry_hours
        self.memory = {}
        self.load()

    def load(self):
        if os.path.exists(self.memory_file):
            with open(self.memory_file, 'r') as f:
                try:
                    self.memory = json.load(f)
                except json.JSONDecodeError:
                    self.memory = {}
        else:
            self.memory = {}

    def save(self):
        parent = os.path.dirname(self.memory_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.memory_file, 'w') as f:
            json.dump(self.memory, f, indent=2, default=str)

    def already_traded(self, symbol, signal_time, direction) -> bool:
        key = f"{symbol}_{direction}"
        if key not in self.memory:
            return False

        existing = self.memory[key]
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        last_signal_time = _to_naive_utc(existing['signal_time'])
        marked_at = _to_naive_utc(existing.get('marked_at', existing['signal_time']))

        if (now_utc - marked_at) > timedelta(hours=self.expiry_hours):
            self.memory.pop(key, None)
            self.save()
            return False

        sig_dt = _to_naive_utc(signal_time)
        return last_signal_time >= sig_dt

    def mark_traded(self, symbol, signal_time, direction):
        key = f"{symbol}_{direction}"
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        self.memory[key] = {
            "signal_time": str(_to_naive_utc(signal_time)),
            "marked_at": str(now_utc),
        }
        self.save()

    def clear(self):
        self.memory = {}
        self.save()
