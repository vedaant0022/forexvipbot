import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from core.memory_tracker import MemoryTracker
from live_runner import _active_symbols_for_time, _fmt_price


class TestLiveAndMemoryTracker(unittest.TestCase):
    def test_memory_tracker_expiry_actually_triggers_after_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem_path = os.path.join(tmp, "trade_memory.json")
            tracker = MemoryTracker(memory_file=mem_path, expiry_hours=48)

            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            sig_time = now_utc - timedelta(hours=1)
            tracker.mark_traded("XAUUSDm", sig_time, "long")
            self.assertTrue(tracker.already_traded("XAUUSDm", sig_time, "long"))

            # Backdate marked_at past 48h expiry -> should expire and return False even for same timestamp.
            tracker.memory["XAUUSDm_long"]["marked_at"] = str(now_utc - timedelta(hours=50))
            tracker.save()

            tracker2 = MemoryTracker(memory_file=mem_path, expiry_hours=48)
            self.assertFalse(tracker2.already_traded("XAUUSDm", sig_time, "long"))
            self.assertNotIn("XAUUSDm_long", tracker2.memory)

    def test_price_formatting_handles_fx_and_indices(self):
        self.assertEqual(_fmt_price("EURUSDm", 1.123456), "1.12346")
        self.assertEqual(_fmt_price("XAUUSDm", 2650.456), "2650.46")

    def test_active_symbols_weekend_keeps_crypto_only(self):
        syms = ["XAUUSDm", "EURUSDm", "AUDUSDm", "BTCUSDm"]
        friday = datetime(2026, 11, 27, 12, 0)  # weekday
        saturday = datetime(2026, 11, 28, 12, 0)  # weekend
        self.assertEqual(_active_symbols_for_time(syms, friday), syms)
        self.assertEqual(_active_symbols_for_time(syms, saturday), ["BTCUSDm"])


if __name__ == "__main__":
    unittest.main()
