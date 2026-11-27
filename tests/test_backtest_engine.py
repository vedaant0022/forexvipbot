import os
import tempfile
import unittest

import numpy as np
import pandas as pd

from core.backtest_engine import (
    TRADE_COLUMNS,
    BacktestConfig,
    backtest_signals,
    compute_atr,
    run_backtest,
    run_portfolio_backtest,
    split_in_out_sample,
)
from core.signal_engine import generate_signals


def _make_ohlc(closes, highs=None, lows=None, opens=None, start="2025-07-01 00:00:00"):
    n = len(closes)
    times = pd.date_range(start, periods=n, freq="1h")
    closes = np.asarray(closes, dtype=float)
    opens = closes.copy() if opens is None else np.asarray(opens, dtype=float)
    highs = np.maximum(opens, closes) + 0.0010 if highs is None else np.asarray(highs, dtype=float)
    lows = np.minimum(opens, closes) - 0.0010 if lows is None else np.asarray(lows, dtype=float)
    return pd.DataFrame({
        "time": times,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
    })


class TestBacktestEngine(unittest.TestCase):
    def test_signal_index_mismatch_does_not_corrupt_atr_or_cooldown(self):
        # 25 bars; signal occurs on bar 20, but signals df has reset index 0.
        closes = [1.1000] * 25
        highs = [1.1010] * 25
        lows = [1.0990] * 25
        # Bar 21 hits TP cleanly for a long trade (ATR ~= 0.0020).
        highs[21] = 1.1200
        lows[21] = 1.0995
        df_price = _make_ohlc(closes, highs=highs, lows=lows)

        # Pass atr_series aligned to df_price (where index 0 would be tiny/NaN if std, or valid ATR).
        atr = pd.Series([0.0020] * 25, index=df_price.index)
        atr.iloc[0] = np.nan  # If engine mistakenly used signals.index (0), it would skip the signal!

        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[20], "close": 1.1000, "direction": "long"}
        ])  # index is [0]

        with tempfile.TemporaryDirectory() as tmp:
            trades = backtest_signals(
                signals,
                df_price,
                "EURUSDm",
                atr_series=atr,
                spread_pips=0.0,
                output_path=tmp,
                use_mt5_specs=False,
            )
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades.iloc[0]["result"], "win")
            self.assertTrue(os.path.exists(os.path.join(tmp, "EURUSDm_trades.csv")))

    def test_max_concurrent_trades_prevents_stacking(self):
        # Flat price until bar 5 hits TP, signals fired on bars 1, 2, 3, 4.
        closes = [1.1000] * 10
        highs = [1.1005] * 10
        lows = [1.0995] * 10
        highs[5] = 1.1100
        df_price = _make_ohlc(closes, highs=highs, lows=lows)
        atr = pd.Series([0.0010] * 10, index=df_price.index)

        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[i], "close": 1.1000, "direction": "long"}
            for i in [1, 2, 3, 4]
        ])

        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(spread_pips=0.0, max_concurrent_trades=1, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.skipped["max_concurrent"], 3)

    def test_cooldown_counts_actual_bars_from_loss_exit(self):
        closes = [1.1000] * 20
        highs = [1.1005] * 20
        lows = [1.0995] * 20
        # Trade 1 enters at bar 1, loses at bar 2.
        lows[2] = 1.0950
        # Trade 2 at bar 5 is within cooldown (5 - 2 = 3 <= 4).
        # Trade 3 at bar 7 is outside cooldown (7 - 2 = 5 > 4) and wins at bar 8.
        highs[8] = 1.1100
        df_price = _make_ohlc(closes, highs=highs, lows=lows)
        atr = pd.Series([0.0010] * 20, index=df_price.index)

        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"},
            {"time": df_price["time"].iloc[5], "close": 1.1000, "direction": "long"},
            {"time": df_price["time"].iloc[7], "close": 1.1000, "direction": "long"},
        ])

        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(cooldown_bars=4, spread_pips=0.0, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 2)
        self.assertEqual(res.skipped["cooldown"], 1)
        self.assertEqual(list(res.trades["result"]), ["loss", "win"])

    def test_btcusd_sizing_and_risk_overage_protection(self):
        # Moderate stop ($500) -> 0.05 lot (~$25 risk on $5000 account).
        # Huge stop ($5000) -> 0.01 min lot risks $50 > 1.25 * $25 -> rejected!
        closes = [100000.0] * 6
        highs = [100100.0] * 6
        lows = [99900.0] * 6
        highs[2] = 102000.0
        df_price = _make_ohlc(closes, highs=highs, lows=lows)
        atr = pd.Series([500.0, 500.0, 500.0, 5000.0, 500.0, 500.0], index=df_price.index)

        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[1], "close": 100000.0, "direction": "long"},
            {"time": df_price["time"].iloc[3], "close": 100000.0, "direction": "long"},
        ])

        res = run_backtest(
            signals,
            df_price,
            "BTCUSDm",
            atr_series=atr,
            config=BacktestConfig(spread_pips=0.0, max_risk_overage=1.25, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades.iloc[0]["lot_size"], 0.05)
        self.assertEqual(res.skipped["risk_too_high"], 1)

    def test_spread_gap_slippage_and_commission_for_long_and_short(self):
        # Long entry pays spread at entry; gap below SL fills at open, not SL.
        closes = [1.1000, 1.1000, 1.0950, 1.0950]
        opens = [1.1000, 1.1000, 1.0960, 1.0950]  # Bar 2 gaps down to 1.0960 (< SL ~1.0982)
        highs = [1.1005, 1.1005, 1.0965, 1.0955]
        lows = [1.0995, 1.0995, 1.0940, 1.0945]
        df_price = _make_ohlc(closes, highs=highs, lows=lows, opens=opens)
        atr = pd.Series([0.0020] * 4, index=df_price.index)

        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"},
        ])
        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(
                spread_pips=2.0,
                slippage_pips=0.5,
                commission_per_lot=7.0,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        t = res.trades.iloc[0]
        self.assertAlmostEqual(t["entry_price"], 1.10025, places=6)
        self.assertEqual(t["exit_reason"], "sl_gap")
        self.assertAlmostEqual(t["exit_price"], 1.09595, places=6)
        self.assertGreater(t["commission_$"], 0.0)
        self.assertEqual(res.summary["final_balance_$"], round(5000.0 + t["PnL_$"], 2))

        # Short exit triggers when Ask (bar_high + spread) reaches SL.
        df_short = _make_ohlc(
            [1.1000, 1.1000, 1.1000],
            opens=[1.1000, 1.1000, 1.1000],
            highs=[1.1005, 1.1005, 1.10185],  # Bid high is 1.10185 < SL 1.1020, but Ask = 1.10205 >= SL!
            lows=[1.0995, 1.0995, 1.0995],
        )
        atr_s = pd.Series([0.0020] * 3, index=df_short.index)
        sig_s = pd.DataFrame([{"time": df_short["time"].iloc[1], "close": 1.1000, "direction": "short"}])
        res_s = run_backtest(
            sig_s,
            df_short,
            "EURUSDm",
            atr_series=atr_s,
            config=BacktestConfig(spread_pips=2.0, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(res_s.trades.iloc[0]["result"], "loss")
        self.assertEqual(res_s.trades.iloc[0]["exit_reason"], "sl")

    def test_signal_mode_rejects_inverted_stops_and_handles_open_at_end(self):
        df_price = _make_ohlc([1.1000, 1.1000, 1.1005, 1.1010])
        signals = pd.DataFrame([
            # Inverted stop_level (> close for long) -> skipped
            {"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long", "stop_level": 1.1050, "tp_level": 1.1100},
            # Valid stop/tp that stays open until end_of_data
            {"time": df_price["time"].iloc[2], "close": 1.1005, "direction": "long", "stop_level": 1.0900, "tp_level": 1.1200},
        ])
        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            config=BacktestConfig(sl_tp_mode="signal", spread_pips=0.0, close_open_at_end=True, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(res.skipped["invalid_sl_tp"], 1)
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades.iloc[0]["result"], "open")
        self.assertEqual(res.trades.iloc[0]["exit_reason"], "end_of_data")

    def test_empty_signals_returns_schema_preserving_dataframe(self):
        df_price = _make_ohlc([1.1000, 1.1010, 1.1020])
        empty_sig = pd.DataFrame(columns=["time", "close", "direction"])
        trades = backtest_signals(empty_sig, df_price, "EURUSDm", output_path=None, use_mt5_specs=False)
        self.assertTrue(trades.empty)
        self.assertEqual(list(trades.columns), TRADE_COLUMNS)

    def test_end_to_end_with_signal_engine_and_wilder_atr(self):
        rng = np.random.default_rng(42)
        h1_times = pd.date_range("2025-01-01", periods=300, freq="1h")
        h1_close = 1.1000 + np.cumsum(rng.normal(0.0001, 0.0012, size=300))
        h1 = pd.DataFrame({
            "time": h1_times,
            "open": np.r_[h1_close[0], h1_close[:-1]],
            "high": h1_close + np.abs(rng.normal(0.0010, 0.0005, size=300)),
            "low": h1_close - np.abs(rng.normal(0.0010, 0.0005, size=300)),
            "close": h1_close,
        })
        h4 = h1.set_index("time").resample("4h").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()
        d1 = h1.set_index("time").resample("1D").agg({
            "open": "first", "high": "max", "low": "min", "close": "last"
        }).dropna().reset_index()

        signals = generate_signals(d1, h4, h1)
        atr = compute_atr(h1)
        trades = backtest_signals(signals, h1, "EURUSDm", atr_series=atr, output_path=None, use_mt5_specs=False)
        self.assertEqual(list(trades.columns), TRADE_COLUMNS)
        self.assertIn("summary", trades.attrs)
        self.assertIn("equity_curve", trades.attrs)

    def test_dynamic_quote_usd_pip_value_usdjpy(self):
        # At USDJPY = 150.0, 1 pip (0.01) per 1.0 lot = 1000 / 150 = $6.6667 (not hardcoded 9.5).
        df_price = _make_ohlc(
            [150.0, 150.0, 151.0, 151.0],
            highs=[150.1, 150.1, 151.5, 151.5],
            lows=[149.9, 149.9, 149.9, 150.9],
        )
        atr = pd.Series([0.50] * 4, index=df_price.index)
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 150.0, "direction": "long"}])
        res = run_backtest(
            signals,
            df_price,
            "USDJPYm",
            atr_series=atr,
            config=BacktestConfig(spread_pips=0.0, use_mt5_specs=False),
            output_path=None,
        )
        t = res.trades.iloc[0]
        # 50 pips SL * $6.6667/pip = $333.33 risk per lot -> $25 / $333.33 = 0.075 -> 0.07 lot.
        self.assertEqual(t["lot_size"], 0.07)
        self.assertAlmostEqual(t["PnL_$"], round(100.0 * (1000.0 / 150.0) * 0.07, 2), places=2)

    def test_opposite_overlap_blocked_even_with_higher_concurrency(self):
        df_price = _make_ohlc(
            [1.1000, 1.1000, 1.1000, 1.1050],
            highs=[1.1005, 1.1005, 1.1005, 1.1055],
            lows=[1.0995, 1.0995, 1.0995, 1.0995],
        )
        atr = pd.Series([0.0010] * 4, index=df_price.index)
        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"},
            {"time": df_price["time"].iloc[2], "close": 1.1000, "direction": "short"},
        ])
        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(
                max_concurrent_trades=2,
                allow_opposite_overlap=False,
                spread_pips=0.0,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.skipped["opposite_open"], 1)

    def test_compound_balance_and_drawdown_summary(self):
        # Trade 1 wins (+$120 at 2% risk on $5000 -> balance $5120), so Trade 2 sizes larger (0.51 vs 0.50).
        closes = [1.1000, 1.1000, 1.1025, 1.1025, 1.1055]
        opens = [1.1000, 1.1000, 1.1000, 1.1025, 1.1025]
        highs = [1.1005, 1.1005, 1.1030, 1.1030, 1.1060]
        lows = [1.0995, 1.0995, 1.0995, 1.1020, 1.1020]
        df_price = _make_ohlc(closes, highs=highs, lows=lows, opens=opens)
        atr = pd.Series([0.0020] * 5, index=df_price.index)
        signals = pd.DataFrame([
            {"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"},
            {"time": df_price["time"].iloc[3], "close": 1.1025, "direction": "long"},
        ])
        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(
                risk_pct=0.02,
                rr_ratio=1.2,
                spread_pips=0.0,
                compound_balance=True,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        self.assertEqual(list(res.trades["result"]), ["win", "win"])
        self.assertGreater(res.trades.iloc[1]["lot_size"], res.trades.iloc[0]["lot_size"])

        # Now test drawdown & profit factor with 1 win followed by 1 loss (no gap).
        df_dd = _make_ohlc(
            [1.1000, 1.1000, 1.1025, 1.1025, 1.1012],
            opens=[1.1000, 1.1000, 1.1000, 1.1025, 1.1025],
            highs=[1.1005, 1.1005, 1.1030, 1.1030, 1.1026],
            lows=[1.0995, 1.0995, 1.0995, 1.1020, 1.1010],
        )
        atr_dd = pd.Series([0.0010] * 5, index=df_dd.index)
        res_dd = run_backtest(
            signals,
            df_dd,
            "EURUSDm",
            atr_series=atr_dd,
            config=BacktestConfig(spread_pips=0.0, compound_balance=True, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(list(res_dd.trades["result"]), ["win", "loss"])
        self.assertEqual(res_dd.summary["wins"], 1)
        self.assertEqual(res_dd.summary["losses"], 1)
        self.assertLess(res_dd.summary["max_drawdown_$"], 0.0)
        self.assertGreater(res_dd.summary["profit_factor"], 1.5)

    def test_split_in_out_sample_chronological(self):
        df_price = _make_ohlc([1.1000] * 10)
        trades = pd.DataFrame([
            {"entry_time": df_price["time"].iloc[1], "exit_time": df_price["time"].iloc[2], "result": "win", "PnL_$": 50.0},
            {"entry_time": df_price["time"].iloc[7], "exit_time": df_price["time"].iloc[8], "result": "loss", "PnL_$": -25.0},
        ])
        split_dt, is_sum, oos_sum = split_in_out_sample(trades, df_price, split_ratio=0.6)
        self.assertEqual(split_dt, df_price["time"].iloc[6])
        self.assertEqual(is_sum["total_trades"], 1)
        self.assertEqual(is_sum["total_pnl_$"], 50.0)
        self.assertEqual(oos_sum["total_trades"], 1)
        self.assertEqual(oos_sum["total_pnl_$"], -25.0)

    def test_enter_on_next_open_and_rollover_spread_and_swap(self):
        # Bar 1 (20:00) signals long; bar 2 opens at 21:00 (rollover spread), crosses 22:00 Wednesday (3x swap), exits at 23:00.
        times = pd.date_range("2026-10-14 19:00:00", periods=5, freq="1h")  # 2026-10-14 is Wednesday
        df_price = pd.DataFrame({
            "time": times,
            "open": [1.1000, 1.1000, 1.1010, 1.1015, 1.1040],
            "high": [1.1005, 1.1005, 1.1018, 1.1020, 1.1060],
            "low": [1.0995, 1.0995, 1.1008, 1.1010, 1.1035],
            "close": [1.1000, 1.1002, 1.1015, 1.1018, 1.1055],
        })
        atr = pd.Series([0.0010] * 5, index=df_price.index)
        signals = pd.DataFrame([{"time": times[1], "close": 1.1002, "direction": "long"}])

        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(
                enter_on_next_open=True,
                spread_pips=1.0,
                rollover_spread_mult=2.0,
                rollover_hours_utc=(21,),
                rollover_utc_hour=22,
                swap_per_lot_long=-5.0,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        t = res.trades.iloc[0]
        self.assertEqual(t["entry_time"], times[2])
        # Bar 2 is 21:00 (rollover), so spread doubles from 1.0 to 2.0 pips (+0.0002).
        self.assertAlmostEqual(t["entry_price"], 1.1012, places=6)
        # Held across 22:00 on Wednesday -> 3x swap applied!
        self.assertAlmostEqual(t["swap_$"], round(-5.0 * t["lot_size"] * 3, 2), places=2)

    def test_subbar_ambiguity_resolves_tp_first(self):
        # H1 bar 2 touches BOTH SL and TP; M5 sub-bars hit TP first at 01:05 before dropping to SL at 01:20.
        df_price = _make_ohlc(
            [1.1000, 1.1000, 1.0950],
            opens=[1.1000, 1.1000, 1.1000],
            highs=[1.1005, 1.1005, 1.1030],
            lows=[1.0995, 1.0995, 1.0980],
        )
        atr = pd.Series([0.0010] * 3, index=df_price.index)
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"}])
        sub_times = pd.date_range(df_price["time"].iloc[2], periods=4, freq="5min")
        subbars = pd.DataFrame({
            "time": sub_times,
            "open": [1.1000, 1.1015, 1.1010, 1.0990],
            "high": [1.1015, 1.1025, 1.1015, 1.0995],
            "low": [1.0998, 1.1010, 1.0985, 1.0980],
            "close": [1.1015, 1.1020, 1.0990, 1.0985],
        })
        res = run_backtest(
            signals,
            df_price,
            "EURUSDm",
            atr_series=atr,
            config=BacktestConfig(spread_pips=0.0, use_mt5_specs=False),
            output_path=None,
            subbar_data=subbars,
        )
        self.assertEqual(res.trades.iloc[0]["result"], "win")
        self.assertEqual(res.trades.iloc[0]["exit_reason"], "tp_subbar")

    def test_cross_pair_pip_value_and_shared_portfolio_caps(self):
        # Test dynamic JPY cross pip value using historical USDJPY quote rate series.
        df_ej = _make_ohlc(
            [160.0, 160.0, 161.0, 161.5],
            highs=[160.1, 160.1, 161.2, 161.6],
            lows=[159.9, 159.9, 159.9, 161.0],
        )
        uj_series = pd.Series([150.0] * 4, index=pd.DatetimeIndex(df_ej["time"]))
        atr_ej = pd.Series([0.50] * 4, index=df_ej.index)
        sig_ej = pd.DataFrame([{"time": df_ej["time"].iloc[1], "close": 160.0, "direction": "long"}])
        res_ej = run_backtest(
            sig_ej, df_ej, "EURJPYm", atr_series=atr_ej,
            config=BacktestConfig(spread_pips=0.0, use_mt5_specs=False),
            output_path=None, quote_rate_series=uj_series,
        )
        self.assertEqual(res_ej.trades.iloc[0]["lot_size"], 0.07)

        # Shared portfolio simulation caps currency exposure (max 1 USD trade at a time).
        df_eu = _make_ohlc([1.1000] * 5, highs=[1.1005, 1.1005, 1.1005, 1.1005, 1.1050], lows=[1.0995] * 5)
        df_gu = _make_ohlc([1.2500] * 5, highs=[1.2505, 1.2505, 1.2505, 1.2505, 1.2550], lows=[1.2495] * 5)
        atr_fx = pd.Series([0.0010] * 5, index=df_eu.index)
        port = run_portfolio_backtest(
            {
                "EURUSDm": {"signals": pd.DataFrame([{"time": df_eu["time"].iloc[1], "close": 1.1000, "direction": "long"}]), "price_data": df_eu, "atr_series": atr_fx},
                "GBPUSDm": {"signals": pd.DataFrame([{"time": df_gu["time"].iloc[1], "close": 1.2500, "direction": "long"}]), "price_data": df_gu, "atr_series": atr_fx},
            },
            config=BacktestConfig(spread_pips=0.0, use_mt5_specs=False),
            max_portfolio_concurrent=3,
            max_currency_exposure=1,
            output_path=None,
        )
        self.assertEqual(len(port.trades), 1)
        self.assertEqual(port.skipped["currency_exposure"], 1)

    def test_partial_scale_out_and_breakeven_runner(self):
        # Enter 0.25 lot at 1.1000 (SL=1.0990, TP=1.1030 for 3:1).
        # Bar 2 hits +1.5R (1.1015) -> closes half (0.12 lot) at +1.5R and moves SL to BE (1.1000).
        # Bar 3 drops back to 1.1000 -> remaining 0.13 lot exits at breakeven ('be_sl').
        df_price = _make_ohlc(
            [1.1000, 1.1000, 1.1018, 1.1002],
            opens=[1.1000, 1.1000, 1.1002, 1.1015],
            highs=[1.1005, 1.1005, 1.1020, 1.1016],
            lows=[1.0995, 1.0995, 1.0998, 1.0999],
        )
        atr = pd.Series([0.0010] * 4, index=df_price.index)
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"}])

        res = run_backtest(
            signals, df_price, "EURUSDm", atr_series=atr,
            config=BacktestConfig(
                rr_ratio=3.0,
                spread_pips=0.0,
                partial_tp_r=1.5,
                partial_tp_fraction=0.5,
                move_to_be_on_partial=True,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 2)
        p_leg, r_leg = res.trades.iloc[0], res.trades.iloc[1]
        self.assertEqual(p_leg["exit_reason"], "partial_tp")
        self.assertEqual(p_leg["lot_size"], 0.12)
        self.assertAlmostEqual(p_leg["PnL_$"], 18.0, places=2)
        self.assertEqual(r_leg["exit_reason"], "be_sl")
        self.assertEqual(r_leg["result"], "breakeven")
        self.assertEqual(r_leg["lot_size"], 0.13)
        self.assertAlmostEqual(r_leg["PnL_$"], 0.0, places=2)
        self.assertEqual(res.summary["final_balance_$"], 5018.0)

    def test_partial_scale_out_respects_min_lot_floor(self):
        # 0.01 lot cannot be split in MT5, so no partial leg is closed; SL still moves to BE.
        df_price = _make_ohlc(
            [1.1000, 1.1000, 1.1020, 1.1002],
            opens=[1.1000, 1.1000, 1.1002, 1.1015],
            highs=[1.1005, 1.1005, 1.1025, 1.1016],
            lows=[1.0995, 1.0995, 1.0998, 1.0999],
        )
        atr = pd.Series([0.0025] * 4, index=df_price.index)  # SL=25 pips on 0.01 lot -> risk $2.50 with risk_pct=0.0005
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"}])
        res = run_backtest(
            signals, df_price, "EURUSDm", atr_series=atr,
            config=BacktestConfig(
                risk_pct=0.0005,
                rr_ratio=3.0,
                spread_pips=0.0,
                partial_tp_r=0.8,
                move_to_be_on_partial=True,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades.iloc[0]["exit_reason"], "be_sl")

    def test_atr_trailing_stop_locks_in_profit(self):
        # Entry at 1.1000 (SL=1.0990, TP=1.1050). Bar 2 rallies to 1.1030 -> trail SL ratchets to 1.1015.
        # Bar 3 pulls back to 1.1010 -> stops out at 1.1015 as a winning 'trail_sl'.
        df_price = _make_ohlc(
            [1.1000, 1.1000, 1.1025, 1.1012],
            opens=[1.1000, 1.1000, 1.1002, 1.1025],
            highs=[1.1005, 1.1005, 1.1030, 1.1026],
            lows=[1.0995, 1.0995, 1.0998, 1.1010],
        )
        atr = pd.Series([0.0010] * 4, index=df_price.index)
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 1.1000, "direction": "long"}])
        res = run_backtest(
            signals, df_price, "EURUSDm", atr_series=atr,
            config=BacktestConfig(
                rr_ratio=5.0,
                spread_pips=0.0,
                trail_atr_mult=1.5,
                trail_activation_r=1.0,
                use_mt5_specs=False,
            ),
            output_path=None,
        )
        t = res.trades.iloc[0]
        self.assertEqual(t["exit_reason"], "trail_sl")
        self.assertEqual(t["result"], "win")
        self.assertAlmostEqual(t["exit_price"], 1.1015, places=6)
        self.assertGreater(t["PnL_$"], 0.0)

    def test_momentum_ema_and_stagnation_time_stop_exits(self):
        # EMA cross exit: price drops below EMA21 on bar 3 without hitting SL.
        df_price = _make_ohlc(
            [1.1000, 1.1020, 1.1025, 1.0990],
            opens=[1.1000, 1.1000, 1.1020, 1.1024],
            highs=[1.1005, 1.1022, 1.1028, 1.1025],
            lows=[1.0995, 1.0998, 1.1018, 1.0988],
        )
        atr = pd.Series([0.0050] * 4, index=df_price.index)
        signals = pd.DataFrame([{"time": df_price["time"].iloc[1], "close": 1.1020, "direction": "long"}])
        res_ema = run_backtest(
            signals, df_price, "EURUSDm", atr_series=atr,
            config=BacktestConfig(spread_pips=0.0, exit_on_ema_cross=True, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(res_ema.trades.iloc[0]["exit_reason"], "ema_exit")

        # Stagnation time-stop: trade stays flat for 3 bars (<0.5R) and exits on bar 4.
        df_flat = _make_ohlc([1.1000] * 6, highs=[1.1002] * 6, lows=[1.0998] * 6)
        atr_flat = pd.Series([0.0020] * 6, index=df_flat.index)
        sig_flat = pd.DataFrame([{"time": df_flat["time"].iloc[1], "close": 1.1000, "direction": "long"}])
        res_time = run_backtest(
            sig_flat, df_flat, "EURUSDm", atr_series=atr_flat,
            config=BacktestConfig(spread_pips=0.0, max_hold_bars=3, stagnation_min_r=0.5, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(res_time.trades.iloc[0]["exit_reason"], "time_stop")
        self.assertEqual(res_time.trades.iloc[0]["exit_time"], df_flat["time"].iloc[4])

    def test_h4_flip_early_exit(self):
        # 25 H4 bars rising then dropping sharply on bar 23 (available after bar 23 closes = +4h).
        h4_times = pd.date_range("2026-01-01 00:00:00", periods=25, freq="4h")
        h4_close = [1.1000 + 0.0010 * i for i in range(23)] + [1.0800, 1.0800]
        h4 = pd.DataFrame({
            "time": h4_times,
            "open": h4_close,
            "high": [c + 0.0005 for c in h4_close],
            "low": [c - 0.0005 for c in h4_close],
            "close": h4_close,
        })
        # H1 bars spanning around H4 bar 23 open (2026-01-04 20:00) through bar 24 close (+4h = 2026-01-05 00:00).
        h1_times = pd.date_range("2026-01-04 16:00:00", "2026-01-05 04:00:00", freq="1h")
        h1 = _make_ohlc([1.1200] * len(h1_times), start="2026-01-04 16:00:00")
        h1["high"] = 1.1205
        h1["low"] = 1.1195
        atr = pd.Series([0.0100] * len(h1), index=h1.index)
        sig = pd.DataFrame([{"time": h1["time"].iloc[1], "close": 1.1200, "direction": "long"}])

        res = run_backtest(
            sig, h1, "EURUSDm", atr_series=atr, h4_data=h4,
            config=BacktestConfig(spread_pips=0.0, exit_on_h4_flip=True, use_mt5_specs=False),
            output_path=None,
        )
        self.assertEqual(res.trades.iloc[0]["exit_reason"], "h4_flip_exit")
        self.assertEqual(res.trades.iloc[0]["exit_time"], pd.Timestamp("2026-01-05 00:00:00"))


if __name__ == "__main__":
    unittest.main()
