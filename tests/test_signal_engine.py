import unittest

import numpy as np
import pandas as pd

from core.backtest_engine import TRADE_COLUMNS, backtest_signals, compute_atr
from core.signal_engine import SIGNAL_COLUMNS, generate_signals, get_session_params


def _build_mtf_dataset(n_h1=400, seed=42, drift=0.0002):
    rng = np.random.default_rng(seed)
    t_h1 = pd.date_range("2026-01-01 00:00:00", periods=n_h1, freq="1h")
    returns = rng.normal(drift, 0.0015, size=n_h1)
    closes = 1.1000 * np.exp(np.cumsum(returns))
    opens = np.r_[1.1000, closes[:-1]]
    spread_w = np.abs(rng.normal(0.0008, 0.0004, size=n_h1))
    highs = np.maximum(opens, closes) + spread_w
    lows = np.minimum(opens, closes) - spread_w
    h1 = pd.DataFrame({
        "time": t_h1,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
    })
    h4 = h1.set_index("time").resample("4h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last"
    }).dropna().reset_index()
    d1 = h1.set_index("time").resample("1D").agg({
        "open": "first", "high": "max", "low": "min", "close": "last"
    }).dropna().reset_index()
    return d1, h4, h1


class TestSignalEngine(unittest.TestCase):
    def test_strict_prefix_invariance_no_lookahead_bias(self):
        d1, h4, h1 = _build_mtf_dataset(n_h1=480, seed=10)
        cutoff_time = h1["time"].iloc[300]

        # Prefix datasets strictly available at cutoff_time (plus in-progress current D1/H4 bars if truncated).
        h1_prefix = h1[h1["time"] <= cutoff_time].copy()
        h4_prefix = h4[h4["time"] + pd.Timedelta(hours=4) <= cutoff_time].copy()
        d1_prefix = d1[d1["time"] <= cutoff_time].copy()

        sig_prefix = generate_signals(
            d1_prefix, h4_prefix, h1_prefix,
            score_threshold=3, apply_session_filter=False, apply_volatility_filter=False,
            apply_adx_filter=True, min_adx=15.0, require_d1_slope=True,
        )

        # Mutate future bars wildly after cutoff_time to expose any lookahead leak.
        h1_mut = h1.copy()
        h1_mut.loc[h1_mut["time"] > cutoff_time, ["open", "high", "low", "close"]] *= 3.5
        h4_mut = h4.copy()
        h4_mut.loc[h4_mut["time"] + pd.Timedelta(hours=4) > cutoff_time, ["open", "high", "low", "close"]] *= 3.5
        d1_mut = d1.copy()
        d1_mut.loc[d1_mut["time"] > cutoff_time, ["open", "high", "low", "close"]] *= 0.25

        sig_full = generate_signals(
            d1_mut, h4_mut, h1_mut,
            score_threshold=3, apply_session_filter=False, apply_volatility_filter=False,
            apply_adx_filter=True, min_adx=15.0, require_d1_slope=True,
        )
        sig_full_upto = sig_full[sig_full["time"] <= cutoff_time].reset_index(drop=True)

        pd.testing.assert_frame_equal(sig_prefix, sig_full_upto)

    def test_d1_same_day_close_does_not_leak_into_earlier_h1_bars(self):
        # Days 0..24 trend UP (D1 close > EMA21). Day 25 crashes sharply so D1 close < EMA21.
        # H1 bars during Day 25 morning must still see Day 24's UP bias, not Day 25's eventual crash.
        d1_times = pd.date_range("2026-01-01", periods=26, freq="1D")
        d1_close = [1.00 + 0.01 * i for i in range(25)] + [0.50]
        d1 = pd.DataFrame({
            "time": d1_times,
            "open": d1_close,
            "high": [c + 0.005 for c in d1_close],
            "low": [c - 0.005 for c in d1_close],
            "close": d1_close,
        })

        # Build H1 series up to Day 25 10:00 trending slightly up prior to late crash.
        h1_times = pd.date_range("2026-01-01 00:00:00", "2026-01-26 10:00:00", freq="1h")
        h1_c = np.linspace(1.10, 1.30, len(h1_times))
        h1 = pd.DataFrame({
            "time": h1_times,
            "open": h1_c - 0.001,
            "high": h1_c + 0.002,
            "low": h1_c - 0.0015,
            "close": h1_c,
        })
        h4 = h1.set_index("time").resample("4h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()

        # If Day 25 D1 crash leaked into Day 25 04:00-10:00 H1 bars, long trend alignment would block Day 25 signals.
        sig_day25_crash = generate_signals(
            d1, h4, h1,
            score_threshold=2,
            apply_session_filter=False,
            apply_volatility_filter=False,
            require_trend_alignment=True,
        )
        d1_no_crash = d1.copy()
        d1_no_crash.loc[25, ["open", "high", "low", "close"]] = 1.50
        sig_day25_pump = generate_signals(
            d1_no_crash, h4, h1,
            score_threshold=2,
            apply_session_filter=False,
            apply_volatility_filter=False,
            require_trend_alignment=True,
        )
        pd.testing.assert_frame_equal(
            sig_day25_crash[sig_day25_crash["time"] < pd.Timestamp("2026-01-27")],
            sig_day25_pump[sig_day25_pump["time"] < pd.Timestamp("2026-01-27")],
        )

    def test_mixed_datetime_resolutions_and_empty_inputs(self):
        # Empty input returns schema-preserving empty DataFrame.
        empty = pd.DataFrame(columns=["time", "open", "high", "low", "close"])
        res_empty = generate_signals(empty, empty, empty)
        self.assertTrue(res_empty.empty)
        self.assertEqual(list(res_empty.columns), SIGNAL_COLUMNS)

        # MT5-style datetime64[s] timestamps mixed with datetime64[ns] do not raise MergeError.
        d1, h4, h1 = _build_mtf_dataset(n_h1=200, seed=3)
        d1["time"] = d1["time"].dt.as_unit("s")
        h4["time"] = h4["time"].dt.as_unit("s")
        sig = generate_signals(d1, h4, h1, score_threshold=4, apply_session_filter=False)
        self.assertEqual(list(sig.columns), SIGNAL_COLUMNS)

    def test_directional_stops_are_valid_and_integrate_with_backtest(self):
        d1, h4, h1 = _build_mtf_dataset(n_h1=600, seed=99, drift=0.0005)
        sig = generate_signals(d1, h4, h1, score_threshold=4, apply_session_filter=False)
        self.assertFalse(sig.empty)

        longs = sig[sig["direction"] == "long"]
        shorts = sig[sig["direction"] == "short"]
        if not longs.empty:
            valid_l = longs["stop_level"].dropna()
            self.assertTrue((valid_l < longs.loc[valid_l.index, "close"]).all())
        if not shorts.empty:
            valid_s = shorts["stop_level"].dropna()
            self.assertTrue((valid_s > shorts.loc[valid_s.index, "close"]).all())

        atr = compute_atr(h1, period=14)
        trades = backtest_signals(sig, h1, "EURUSDm", atr_series=atr, output_path=None, use_mt5_specs=False)
        self.assertEqual(list(trades.columns), TRADE_COLUMNS)

    def test_adx_filter_blocks_choppy_sideways_market(self):
        # Alternating up/down oscillation keeps ADX low even with volatility spikes.
        n = 240
        t_h1 = pd.date_range("2026-01-01", periods=n, freq="1h")
        osc = np.array([1.1000 + (0.0020 if i % 2 == 0 else -0.0020) for i in range(n)])
        h1 = pd.DataFrame({
            "time": t_h1,
            "open": osc - 0.0005,
            "high": osc + 0.0015,
            "low": osc - 0.0015,
            "close": osc,
        })
        h4 = h1.set_index("time").resample("4h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()
        # Rising D1 so trend alignment passes while H1 stays choppy.
        d1_times = pd.date_range("2025-12-01", "2026-01-12", freq="1D")
        d1_c = np.linspace(1.00, 1.20, len(d1_times))
        d1 = pd.DataFrame({
            "time": d1_times, "open": d1_c, "high": d1_c + 0.002, "low": d1_c - 0.002, "close": d1_c
        })

        sig_no_adx = generate_signals(
            d1, h4, h1,
            score_threshold=2, apply_session_filter=False, apply_volatility_filter=False,
            require_h4_alignment=False, apply_adx_filter=False,
        )
        sig_with_adx = generate_signals(
            d1, h4, h1,
            score_threshold=2, apply_session_filter=False, apply_volatility_filter=False,
            require_h4_alignment=False, apply_adx_filter=True, min_adx=25.0,
        )
        self.assertFalse(sig_no_adx.empty)
        self.assertTrue(sig_with_adx.empty)

    def test_default_session_window_excludes_12_utc(self):
        d1, h4, h1 = _build_mtf_dataset(n_h1=600, seed=99, drift=0.0005)
        sig = generate_signals(d1, h4, h1, score_threshold=3)
        if not sig.empty:
            hours = pd.to_datetime(sig["time"]).dt.hour
            self.assertTrue(((hours >= 3) & (hours <= 11)).all())
            self.assertFalse((hours == 12).any())

    def test_session_params_by_asset_class_and_atr_proximity(self):
        self.assertFalse(get_session_params("BTCUSDm")["apply_session_filter"])
        self.assertEqual(get_session_params("US500m")["session_start_utc"], 13)
        self.assertEqual(get_session_params("XAUUSDm")["session_end_utc"], 11)

        # Verify ATR-normalized proximity differs from overly wide 1% FX default.
        d1, h4, h1 = _build_mtf_dataset(n_h1=400, seed=7, drift=0.0004)
        sig_atr = generate_signals(d1, h4, h1, score_threshold=5, apply_session_filter=False)
        sig_pct = generate_signals(
            d1, h4, h1, score_threshold=5, apply_session_filter=False,
            sr_proximity_pct=0.01, fib_proximity_pct=0.01, retest_proximity_pct=0.003,
        )
        # Tighter ATR proximity must produce <= signals than 110-pip fixed 1% FX threshold.
        self.assertLessEqual(len(sig_atr), len(sig_pct))


if __name__ == "__main__":
    unittest.main()
