import argparse
import os
import sys
from datetime import datetime, timezone

import MetaTrader5 as mt5
import pandas as pd

from core.backtest_engine import (
    BacktestConfig,
    backtest_signals,
    compute_atr,
    run_portfolio_backtest,
    split_in_out_sample,
    summarize_backtest,
)
from core.mt5_connector import connect_to_mt5, get_data, get_subbar_range
from core.signal_engine import generate_signals, get_session_params


# Focused top-performing basket (all 4 symbols positive in both isolated & portfolio tests)
SYMBOLS = [
    'XAUUSDm', 'EURUSDm', 'AUDUSDm', 'BTCUSDm',
]

DATA_DIR = 'data'
D1_BARS = 500
H4_BARS = 2000
H1_BARS = 5000
STALE_DATA_DAYS = 7

SCORE_THRESHOLD = 5
MIN_ADX = 20.0
OOS_SPLIT_RATIO = 0.6
MAX_PORTFOLIO_CONCURRENT = 3
MAX_CURRENCY_EXPOSURE = 2

PRIMARY_EXIT_PARAMS = {
    'stop_atr': 1.5,
    'rr_ratio': 2.5,
    'sl_tp_mode': 'atr',
    'breakeven_r': 1.5,
    'trail_swing': True,
    'trail_activation_r': 1.5,
    'exit_on_ema_cross': True,
    'exit_on_h4_flip': True,
    'min_hold_bars_for_early_exit': 2,
}

VARIANT_PRESETS = [
    ('dyn_swing_rr2.5', PRIMARY_EXIT_PARAMS),
    (
        'dyn_part_rr3.0',
        {
            'stop_atr': 1.5,
            'rr_ratio': 3.0,
            'sl_tp_mode': 'atr',
            'partial_tp_r': 1.5,
            'move_to_be_on_partial': True,
            'exit_on_ema_cross': True,
            'exit_on_h4_flip': True,
            'min_hold_bars_for_early_exit': 2,
        },
    ),
    (
        'dyn_ema_be_rr2',
        {
            'stop_atr': 1.5,
            'rr_ratio': 2.0,
            'sl_tp_mode': 'atr',
            'breakeven_r': 1.5,
            'exit_on_ema_cross': True,
            'exit_on_h4_flip': True,
            'min_hold_bars_for_early_exit': 2,
        },
    ),
    ('static_atr_rr2', {'stop_atr': 1.5, 'rr_ratio': 2.0, 'sl_tp_mode': 'atr'}),
]


def _configure_console_encoding():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _aggregate_summaries(items):
    trades = sum(s['total_trades'] for s in items)
    closed = sum(s['closed_trades'] for s in items)
    wins = sum(s['wins'] for s in items)
    losses = sum(s['losses'] for s in items)
    pnl = sum(s['total_pnl_$'] for s in items)
    gp = sum(s['gross_profit_$'] for s in items)
    gl = sum(s['gross_loss_$'] for s in items)
    win_pct = (wins / closed * 100.0) if closed > 0 else 0.0
    pf = round(gp / gl, 2) if gl > 0 else float('inf')
    pos_syms = sum(1 for s in items if s['total_pnl_$'] > 0)
    return {
        'symbols': len(items),
        'pos_symbols': pos_syms,
        'trades': trades,
        'wins': wins,
        'losses': losses,
        'win_pct': round(win_pct, 2),
        'pnl': round(pnl, 2),
        'pf': pf,
    }


def _load_or_fetch_symbol_data(symbol: str, offline: bool, save_cache: bool) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Load cached OHLC CSVs from data/ when offline, or fetch closed bars from MT5 and cache them."""
    os.makedirs(DATA_DIR, exist_ok=True)
    paths = {tf: os.path.join(DATA_DIR, f"{symbol}_{tf}.csv") for tf in ("D1", "H4", "H1")}

    if offline:
        frames = {}
        for tf, path in paths.items():
            if not os.path.exists(path):
                return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
            df = pd.read_csv(path)
            df['time'] = pd.to_datetime(df['time'])
            frames[tf] = df
        return frames["D1"], frames["H4"], frames["H1"]

    d1 = get_data(symbol, "D1", D1_BARS, closed_only=True)
    h4 = get_data(symbol, "H4", H4_BARS, closed_only=True)
    h1 = get_data(symbol, "H1", H1_BARS, closed_only=True)

    if save_cache and not (d1.empty or h4.empty or h1.empty):
        d1.to_csv(paths["D1"], index=False)
        h4.to_csv(paths["H4"], index=False)
        h1.to_csv(paths["H1"], index=False)

    return d1, h4, h1


def run_all_backtests(offline: bool = False, save_cache: bool = True, use_subbars: bool = True):
    _configure_console_encoding()

    if not offline and not connect_to_mt5():
        raise Exception(
            "Could not connect to MetaTrader 5. Ensure it is open and logged in (or run with --offline using cached data/)."
        )

    portfolio_summaries = []
    portfolio_is = []
    portfolio_oos = []
    variant_is_results = {name: [] for name, _ in VARIANT_PRESETS}
    variant_oos_results = {name: [] for name, _ in VARIANT_PRESETS}
    portfolio_inputs = {}
    stale_symbols = []
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    try:
        for symbol in SYMBOLS:
            print(f"\n🔍 Checking data for {symbol} ({'offline cache' if offline else 'MT5 live'})")
            d1, h4, h1 = _load_or_fetch_symbol_data(symbol, offline=offline, save_cache=save_cache)

            if d1.empty or h4.empty or h1.empty:
                print(f"⚠️ Skipping {symbol} due to missing data")
                continue

            h1_start, h1_end = h1['time'].min(), h1['time'].max()
            print(
                f"✅ Data loaded for {symbol} | D1: {len(d1)} | H4: {len(h4)} | H1: {len(h1)} "
                f"({h1_start:%Y-%m-%d} to {h1_end:%Y-%m-%d})"
            )

            if not offline and (now_utc - h1_end).days > STALE_DATA_DAYS:
                stale_symbols.append((symbol, h1_end))
                print(
                    f"⚠️ [STALE DATA] {symbol} latest H1 bar is {h1_end:%Y-%m-%d %H:%M} "
                    "(open its chart in MT5 to sync recent history)."
                )

            session_cfg = get_session_params(symbol)
            signals = generate_signals(
                d1,
                h4,
                h1,
                score_threshold=SCORE_THRESHOLD,
                apply_adx_filter=True,
                min_adx=MIN_ADX,
                require_d1_slope=True,
                require_h4_alignment=True,
                **session_cfg,
            )
            if signals.empty:
                print(f"📭 No signals generated for {symbol}")
                continue

            print(f"📈 Running backtest for {symbol} with {len(signals)} signals")
            atr_series = compute_atr(h1, period=14)
            subbar_fetcher = (lambda s, e, sym=symbol: get_subbar_range(sym, "M5", s, e)) if (not offline and use_subbars) else None

            trades = backtest_signals(
                signals,
                h1,
                symbol,
                atr_series,
                h4_data=h4,
                enter_on_next_open=True,
                rollover_spread_mult=2.0,
                use_mt5_specs=not offline,
                subbar_fetcher=subbar_fetcher,
                **PRIMARY_EXIT_PARAMS,
            )

            portfolio_inputs[symbol] = {
                'signals': signals,
                'price_data': h1,
                'h4_data': h4,
                'atr_series': atr_series,
                'subbar_fetcher': subbar_fetcher,
            }

            summary = trades.attrs.get('summary') or summarize_backtest(trades)
            split_dt, is_sum, oos_sum = split_in_out_sample(trades, h1, split_ratio=OOS_SPLIT_RATIO)
            portfolio_summaries.append(summary)
            portfolio_is.append(is_sum)
            portfolio_oos.append(oos_sum)

            print(f"📊 {symbol} Results:")
            print(
                f"Trades: {summary['total_trades']} (Wins: {summary['wins']}, Losses: {summary['losses']}, "
                f"Win%: {summary['win_rate_pct']}%) | Net PnL: ${summary['total_pnl_$']:.2f} | "
                f"PF: {summary['profit_factor']} | MaxDD: ${summary['max_drawdown_$']:.2f} ({summary['max_drawdown_pct']:.2f}%)"
            )
            if split_dt is not None:
                print(
                    f"   IS (<{split_dt:%Y-%m-%d}): {is_sum['total_trades']}T, Win% {is_sum['win_rate_pct']}%, ${is_sum['total_pnl_$']:.2f} | "
                    f"OOS (>=): {oos_sum['total_trades']}T, Win% {oos_sum['win_rate_pct']}%, ${oos_sum['total_pnl_$']:.2f}"
                )

            if not trades.empty:
                print(trades[['entry_time', 'exit_time', 'direction', 'result', 'PnL_$']].tail())
            else:
                print(f"⚠️ All signals skipped for {symbol}: {summary['skipped']}")

            for name, params in VARIANT_PRESETS:
                if params == PRIMARY_EXIT_PARAMS:
                    v_is, v_oos = is_sum, oos_sum
                else:
                    v_trades = backtest_signals(
                        signals,
                        h1,
                        symbol,
                        atr_series,
                        output_path=None,
                        h4_data=h4,
                        enter_on_next_open=True,
                        rollover_spread_mult=2.0,
                        use_mt5_specs=not offline,
                        subbar_fetcher=subbar_fetcher,
                        **params,
                    )
                    _, v_is, v_oos = split_in_out_sample(v_trades, h1, split_ratio=OOS_SPLIT_RATIO)
                variant_is_results[name].append(v_is)
                variant_oos_results[name].append(v_oos)

        if portfolio_summaries:
            full_agg = _aggregate_summaries(portfolio_summaries)
            is_agg = _aggregate_summaries(portfolio_is)
            oos_agg = _aggregate_summaries(portfolio_oos)
            print("\n=== ISOLATED-SYMBOL SUMMARY ===")
            print(
                f"FULL: {full_agg['symbols']} symbols ({full_agg['pos_symbols']} profitable) | "
                f"{full_agg['trades']}T ({full_agg['wins']}W/{full_agg['losses']}L, {full_agg['win_pct']}%) | "
                f"PF: {full_agg['pf']} | Net PnL: ${full_agg['pnl']:.2f}"
            )
            print(f"IS  : {is_agg['trades']}T ({is_agg['win_pct']}%) | PF: {is_agg['pf']} | Net PnL: ${is_agg['pnl']:.2f} ({is_agg['pos_symbols']}/{is_agg['symbols']} +)")
            print(f"OOS : {oos_agg['trades']}T ({oos_agg['win_pct']}%) | PF: {oos_agg['pf']} | Net PnL: ${oos_agg['pnl']:.2f} ({oos_agg['pos_symbols']}/{oos_agg['symbols']} +)")

            print("\n=== EXIT VARIANT COMPARISON (IS vs OOS) ===")
            for name, _ in VARIANT_PRESETS:
                vis = _aggregate_summaries(variant_is_results[name])
                voos = _aggregate_summaries(variant_oos_results[name])
                print(
                    f"{name:15s} | IS: {vis['trades']:3d}T {vis['win_pct']:5.1f}% PF={vis['pf']:4.2f} ${vis['pnl']:8.2f} | "
                    f"OOS: {voos['trades']:3d}T {voos['win_pct']:5.1f}% PF={voos['pf']:4.2f} ${voos['pnl']:8.2f} ({voos['pos_symbols']}/{voos['symbols']}+)"
                )

        if portfolio_inputs:
            shared_cfg = BacktestConfig(
                enter_on_next_open=True,
                rollover_spread_mult=2.0,
                use_mt5_specs=not offline,
                **PRIMARY_EXIT_PARAMS,
            )
            port_res = run_portfolio_backtest(
                portfolio_inputs,
                config=shared_cfg,
                max_portfolio_concurrent=MAX_PORTFOLIO_CONCURRENT,
                max_currency_exposure=MAX_CURRENCY_EXPOSURE,
            )
            ps = port_res.summary
            print("\n=== SHARED-ACCOUNT PORTFOLIO SIMULATION ===")
            print(
                f"Trades: {ps['total_trades']} ({ps['wins']}W/{ps['losses']}L, {ps['win_rate_pct']}%) | "
                f"Final Balance: ${ps['final_balance_$']:.2f} | Net PnL: ${ps['total_pnl_$']:.2f} ({ps['return_pct']}%) | "
                f"PF: {ps['profit_factor']} | MaxDD: ${ps['max_drawdown_$']:.2f} ({ps['max_drawdown_pct']:.2f}%)"
            )
            print(f"Skipped (limits): {ps['skipped']}")

        if stale_symbols:
            print("⚠️ Stale MT5 history detected for:", ", ".join(f"{sym} ({dt:%Y-%m-%d})" for sym, dt in stale_symbols))
    finally:
        if not offline:
            mt5.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run causal multi-timeframe backtests.")
    parser.add_argument("--offline", action="store_true", help="Run using cached OHLC CSVs in data/ instead of MT5.")
    args = parser.parse_args()
    run_all_backtests(offline=args.offline)
