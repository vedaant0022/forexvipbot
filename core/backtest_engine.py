from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import pandas as pd

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

from core.signal_engine import align_h4_trend, detect_confirmed_swings


pip_settings: dict[str, dict[str, Any]] = {
    'XAUUSDm': {'pip_size': 0.01, 'pip_value': 1.0, 'spread_pips': 25.0},
    'US500m': {'pip_size': 1.0, 'pip_value': 1.0, 'spread_pips': 1.0},
    'US30m': {'pip_size': 1.0, 'pip_value': 1.0, 'spread_pips': 3.0},
    'USDJPYm': {'pip_size': 0.01, 'pip_value': 6.8, 'quote_usd_numerator': 1000.0, 'spread_pips': 1.5},
    'GBPUSDm': {'pip_size': 0.0001, 'pip_value': 10.0, 'spread_pips': 1.4},
    'EURUSDm': {'pip_size': 0.0001, 'pip_value': 10.0, 'spread_pips': 1.2},
    'GBPJPYm': {'pip_size': 0.01, 'pip_value': 6.8, 'cross_quote_num': 1000.0, 'spread_pips': 2.5},
    'USDCHFm': {'pip_size': 0.0001, 'pip_value': 11.5, 'quote_usd_numerator': 10.0, 'spread_pips': 1.5},
    'AUDUSDm': {'pip_size': 0.0001, 'pip_value': 10.0, 'spread_pips': 1.4},
    'EURJPYm': {'pip_size': 0.01, 'pip_value': 6.8, 'cross_quote_num': 1000.0, 'spread_pips': 2.0},
    'BTCUSDm': {'pip_size': 1.0, 'pip_value': 1.0, 'spread_pips': 20.0},
}

ACCOUNT_BALANCE = 5000.0
RISK_PCT = 0.005  # 0.5% per trade
COOLDOWN_BARS = 10

TRADE_COLUMNS = [
    'symbol',
    'entry_time',
    'exit_time',
    'direction',
    'entry_price',
    'stop_loss',
    'take_profit',
    'exit_price',
    'lot_size',
    'sl_pips',
    'PnL_pips',
    'commission_$',
    'swap_$',
    'PnL_$',
    'balance_after',
    'result',
    'exit_reason',
]


@dataclass
class BacktestConfig:
    """Configuration parameters for causal event-driven backtesting."""

    initial_balance: float = ACCOUNT_BALANCE
    risk_pct: float = RISK_PCT
    rr_ratio: float = 2.0
    stop_atr: float = 1.0
    atr_period: int = 14
    cooldown_bars: int = COOLDOWN_BARS
    max_concurrent_trades: int = 1
    allow_opposite_overlap: bool = False
    compound_balance: bool = True
    sl_tp_mode: str = 'atr'  # 'atr' or 'signal'
    enter_on_next_open: bool = False
    spread_pips: float | None = None
    rollover_spread_mult: float = 1.0
    rollover_hours_utc: tuple[int, ...] = (21, 22)
    slippage_pips: float = 0.0
    commission_per_lot: float = 0.0
    swap_per_lot_long: float = 0.0
    swap_per_lot_short: float = 0.0
    rollover_utc_hour: int = 21
    max_risk_overage: float = 1.25
    close_open_at_end: bool = True
    use_mt5_specs: bool = True
    # Rule-based dynamic exit controls (all opt-in; default None/False preserves static behavior)
    breakeven_r: float | None = None
    partial_tp_r: float | None = None
    partial_tp_fraction: float = 0.5
    move_to_be_on_partial: bool = True
    trail_atr_mult: float | None = None
    trail_swing: bool = False
    trail_activation_r: float = 1.0
    swing_lookback: int = 5
    exit_on_ema_cross: bool = False
    exit_on_h4_flip: bool = False
    max_hold_bars: int | None = None
    stagnation_min_r: float = 0.5
    min_hold_bars_for_early_exit: int = 1


@dataclass
class BacktestResult:
    """Container for backtest outputs, equity curve, summary metrics, and diagnostics."""

    trades: pd.DataFrame
    equity_curve: pd.DataFrame
    summary: dict[str, Any]
    skipped: dict[str, int] = field(default_factory=dict)


def compute_atr(price_data: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Wilder-smoothed Average True Range (ATR) on OHLC bars."""
    if price_data.empty:
        return pd.Series(dtype=float)
    prev_close = price_data['close'].shift(1)
    tr = pd.concat(
        [
            price_data['high'] - price_data['low'],
            (price_data['high'] - prev_close).abs(),
            (price_data['low'] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def _symbol_currencies(symbol: str) -> tuple[str, ...]:
    """Extract currency/exposure tags from common broker symbol names (e.g. EURUSDm -> EUR, USD)."""
    clean = symbol.rstrip('mM._')
    if clean.startswith('US') and len(clean) >= 4 and clean[2:].isdigit():
        return ('USD',)
    if len(clean) >= 6:
        return (clean[:3].upper(), clean[3:6].upper())
    return (clean.upper(),)


def _resolve_instrument_spec(
    symbol: str,
    spread_override: float | None = None,
    use_mt5_specs: bool = True,
) -> dict[str, Any]:
    """Resolve pip size, USD pip value, lot constraints, and spread for a symbol."""
    base = pip_settings.get(
        symbol,
        {'pip_size': 0.0001, 'pip_value': 10.0, 'spread_pips': 1.5},
    )
    spec: dict[str, Any] = {
        'pip_size': float(base['pip_size']),
        'pip_value': float(base['pip_value']),
        'quote_usd_numerator': base.get('quote_usd_numerator'),
        'cross_quote_num': base.get('cross_quote_num'),
        'spread_pips': float(base.get('spread_pips', 0.0)),
        'min_lot': float(base.get('min_lot', 0.01)),
        'max_lot': float(base.get('max_lot', 100.0)),
        'lot_step': float(base.get('lot_step', 0.01)),
    }

    if use_mt5_specs and mt5 is not None and mt5.terminal_info() is not None:
        info = mt5.symbol_info(symbol)
        if info is not None:
            if getattr(info, 'volume_min', 0) > 0:
                spec['min_lot'] = float(info.volume_min)
            if getattr(info, 'volume_max', 0) > 0:
                spec['max_lot'] = float(info.volume_max)
            if getattr(info, 'volume_step', 0) > 0:
                spec['lot_step'] = float(info.volume_step)

            tick_size = float(getattr(info, 'trade_tick_size', 0.0))
            tick_value = float(getattr(info, 'trade_tick_value', 0.0))
            if tick_size > 0 and tick_value > 0:
                spec['pip_value'] = tick_value * (spec['pip_size'] / tick_size)
                spec['quote_usd_numerator'] = None

            if spread_override is None and getattr(info, 'point', 0) > 0 and getattr(info, 'spread', 0) >= 0:
                spec['spread_pips'] = (float(info.spread) * float(info.point)) / spec['pip_size']

    if spread_override is not None:
        spec['spread_pips'] = float(spread_override)

    return spec


def _build_quote_rate_lookup(
    quote_rate_series: pd.Series | None,
    price_times: pd.Series,
) -> pd.Series | None:
    """Align an external quote-conversion rate series (e.g. USDJPY) onto price_times causally."""
    if quote_rate_series is None or quote_rate_series.empty:
        return None
    if isinstance(quote_rate_series.index, pd.DatetimeIndex):
        qdf = pd.DataFrame({
            'time': pd.to_datetime(quote_rate_series.index).as_unit('ns'),
            'rate': quote_rate_series.to_numpy(dtype=float),
        }).sort_values('time')
        tdf = pd.DataFrame({'time': pd.to_datetime(price_times).dt.as_unit('ns')})
        merged = pd.merge_asof(tdf, qdf, on='time', direction='backward')
        return merged['rate']
    if len(quote_rate_series) == len(price_times):
        return pd.Series(quote_rate_series.to_numpy(dtype=float), index=price_times.index)
    return None


def _pip_value_at_bar(
    spec: dict[str, Any],
    price: float,
    cross_quote_rate: float | None = None,
) -> float:
    """Return USD pip value per 1.0 lot, converting USD-base and cross pairs dynamically."""
    if spec.get('cross_quote_num') is not None and cross_quote_rate is not None and cross_quote_rate > 0:
        return float(spec['cross_quote_num']) / float(cross_quote_rate)
    numerator = spec.get('quote_usd_numerator')
    if numerator is not None and price > 0:
        return float(numerator) / price
    return float(spec['pip_value'])


def _align_price_and_atr(
    price_data: pd.DataFrame,
    atr_series: pd.Series | None,
    atr_period: int,
    h4_data: pd.DataFrame | None = None,
    swing_lookback: int = 5,
) -> pd.DataFrame:
    """Sort OHLC data chronologically and align ATR, EMA21, causal swings, and optional H4 trend."""
    required = {'time', 'open', 'high', 'low', 'close'}
    missing = required - set(price_data.columns)
    if missing:
        raise ValueError(f"price_data is missing required columns: {sorted(missing)}")

    df = price_data.copy()
    df['time'] = pd.to_datetime(df['time']).dt.as_unit('ns')

    if atr_series is not None:
        if isinstance(atr_series, pd.Series) and atr_series.index.equals(df.index):
            df['_atr'] = atr_series.to_numpy(dtype=float)
        elif isinstance(atr_series, pd.Series) and isinstance(atr_series.index, pd.DatetimeIndex):
            df['_atr'] = df['time'].map(atr_series).to_numpy(dtype=float)
        elif isinstance(atr_series, pd.Series):
            df['_atr'] = df.index.to_series().map(atr_series).to_numpy(dtype=float)
        else:
            df['_atr'] = np.nan

    df = df.sort_values('time').drop_duplicates(subset=['time'], keep='last').reset_index(drop=True)
    if atr_series is None:
        df['_atr'] = compute_atr(df, period=atr_period).to_numpy(dtype=float)

    df['_ema21'] = df['close'].ewm(span=21, adjust=False).mean()
    sw_h, sw_l = detect_confirmed_swings(df['high'], df['low'], swing_lookback)
    df['_last_hh'] = sw_h.ffill()
    df['_last_ll'] = sw_l.ffill()

    if h4_data is not None and not h4_data.empty:
        h4_up, h4_down = align_h4_trend(df, h4_data)
        df['_h4_up'] = h4_up.to_numpy(dtype=bool)
        df['_h4_down'] = h4_down.to_numpy(dtype=bool)
    else:
        df['_h4_up'] = False
        df['_h4_down'] = False

    return df


def _calculate_lot_size(
    risk_amount: float,
    sl_pips: float,
    pip_value: float,
    spec: dict[str, Any],
    max_risk_overage: float,
) -> float | None:
    """Calculate lot size floored to broker step; return None if min lot exceeds allowed risk."""
    if risk_amount <= 0 or sl_pips <= 0 or pip_value <= 0:
        return None

    lot_step = spec['lot_step']
    min_lot = spec['min_lot']
    max_lot = spec['max_lot']

    raw_lot = risk_amount / (sl_pips * pip_value)
    floored_lot = round(math.floor((raw_lot / lot_step) + 1e-9) * lot_step, 8)

    if floored_lot < min_lot:
        min_lot_risk = min_lot * sl_pips * pip_value
        if min_lot_risk > risk_amount * max_risk_overage:
            return None
        return min_lot

    return min(floored_lot, max_lot)


def _compute_sl_tp(
    direction: str,
    entry_price: float,
    bar_atr: float,
    signal_row: pd.Series,
    config: BacktestConfig,
) -> tuple[float, float] | None:
    """Compute validated (sl, tp) levels for either ATR or signal-level exit modes."""
    mult = 1.0 if direction == 'long' else -1.0

    if config.sl_tp_mode == 'signal':
        sl = signal_row.get('stop_level', np.nan)
        tp = signal_row.get('tp_level', np.nan)
        if pd.isna(sl) or mult * (entry_price - float(sl)) <= 0:
            return None
        sl = float(sl)
        risk_dist = abs(entry_price - sl)
        if pd.isna(tp):
            tp = entry_price + mult * risk_dist * config.rr_ratio
        else:
            tp = float(tp)
            if mult * (tp - entry_price) <= 0:
                return None
        return sl, tp

    if pd.isna(bar_atr) or bar_atr <= 0:
        return None

    risk_dist = float(bar_atr) * config.stop_atr
    if risk_dist <= 0:
        return None
    sl = entry_price - mult * risk_dist
    tp = entry_price + mult * risk_dist * config.rr_ratio
    return sl, tp


def _effective_spread(base_spread: float, bar_time: pd.Timestamp, config: BacktestConfig) -> float:
    """Apply optional rollover spread multiplier during thin liquidity hours."""
    if config.rollover_spread_mult != 1.0 and bar_time.hour in config.rollover_hours_utc:
        return base_spread * config.rollover_spread_mult
    return base_spread


def _single_bar_check(
    is_long: bool,
    sl: float,
    tp: float,
    bar: pd.Series,
    spread: float,
    slippage: float,
    check_open_gap: bool = True,
) -> tuple[float, str, str] | None:
    """Evaluate SL/TP hit on a single OHLC bar; returns (exit_price, result, reason) or None."""
    mult = 1.0 if is_long else -1.0
    open_px = float(bar['open']) if is_long else float(bar['open']) + spread
    adv_px = float(bar['low']) if is_long else float(bar['high']) + spread
    fav_px = float(bar['high']) if is_long else float(bar['low']) + spread

    if check_open_gap:
        if mult * (open_px - sl) <= 0:
            return open_px - mult * slippage, 'loss', 'sl_gap'
        if mult * (open_px - tp) >= 0:
            return tp, 'win', 'tp_gap'

    hit_sl = mult * (adv_px - sl) <= 0
    hit_tp = mult * (fav_px - tp) >= 0

    if hit_sl and hit_tp:
        return None  # Ambiguous; caller may resolve with sub-bars or default to SL.
    if hit_sl:
        return sl - mult * slippage, 'loss', 'sl'
    if hit_tp:
        return tp, 'win', 'tp'
    return None


def _resolve_bar_exit(
    trade: dict[str, Any],
    bar: pd.Series,
    spread: float,
    slippage: float,
    check_open_gap: bool = True,
    subbar_df: pd.DataFrame | None = None,
    subbar_fetcher: Callable[[pd.Timestamp, pd.Timestamp], pd.DataFrame] | None = None,
) -> tuple[float, str, str] | None:
    """Check whether an open trade hits SL or TP on `bar`, using sub-bars if ambiguous."""
    is_long = trade['direction'] == 'long'
    sl = trade['stop_loss']
    tp = trade['take_profit']
    mult = 1.0 if is_long else -1.0

    direct = _single_bar_check(is_long, sl, tp, bar, spread, slippage, check_open_gap=check_open_gap)
    if direct is not None:
        return direct

    adv_px = float(bar['low']) if is_long else float(bar['high']) + spread
    fav_px = float(bar['high']) if is_long else float(bar['low']) + spread
    if not (mult * (adv_px - sl) <= 0 and mult * (fav_px - tp) >= 0):
        return None

    # Both SL and TP touched inside the same bar; resolve chronologically if sub-bars exist.
    bar_start = pd.to_datetime(bar['time'])
    bar_end = bar_start + pd.Timedelta(hours=1)
    subs = None
    if subbar_df is not None and not subbar_df.empty:
        stimes = pd.to_datetime(subbar_df['time'])
        subs = subbar_df[(stimes >= bar_start) & (stimes < bar_end)]
    elif subbar_fetcher is not None:
        subs = subbar_fetcher(bar_start, bar_end)

    if subs is not None and not subs.empty:
        for _, sbar in subs.sort_values('time').iterrows():
            s_res = _single_bar_check(is_long, sl, tp, sbar, spread, slippage, check_open_gap=True)
            if s_res is not None:
                px, res_str, _ = s_res
                return px, res_str, ('sl_subbar' if res_str == 'loss' else 'tp_subbar')
            s_adv = float(sbar['low']) if is_long else float(sbar['high']) + spread
            if mult * (s_adv - sl) <= 0:
                return sl - mult * slippage, 'loss', 'sl_subbar'

    return sl - mult * slippage, 'loss', 'sl'


def _accrue_swap(trade: dict[str, Any], bar_time: pd.Timestamp, config: BacktestConfig) -> None:
    """Accrue daily rollover swap (3x on Wednesday) whenever a trade crosses rollover_utc_hour."""
    swap_rate = config.swap_per_lot_long if trade['direction'] == 'long' else config.swap_per_lot_short
    rollover_day = (bar_time - pd.Timedelta(hours=config.rollover_utc_hour)).date()
    if rollover_day > trade['last_rollover_day']:
        if swap_rate != 0.0:
            triple = 3 if rollover_day.weekday() == 2 else 1
            trade['swap_dollars'] += swap_rate * trade['lot_size'] * triple
        trade['last_rollover_day'] = rollover_day


def _finalize_trade_record(
    trade: dict[str, Any],
    exit_time: pd.Timestamp,
    exit_price: float,
    result: str | None,
    exit_reason: str,
    pip_size: float,
    commission: float,
    balance_before: float,
    lot_override: float | None = None,
    swap_override: float | None = None,
) -> tuple[dict[str, Any], float, float]:
    """Compute realized PnL including commission & swap, update balance, and format trade record."""
    mult = 1.0 if trade['direction'] == 'long' else -1.0
    closed_lots = float(trade['lot_size']) if lot_override is None else float(lot_override)
    profit_pips = mult * (exit_price - trade['entry_price']) / pip_size
    swap_dollars = float(trade.get('swap_dollars', 0.0)) if swap_override is None else float(swap_override)
    net_dollars = profit_pips * trade['pip_value'] * closed_lots - commission + swap_dollars
    balance_after = balance_before + net_dollars

    if result is None:
        if net_dollars > 1e-9:
            final_result = 'win'
        elif net_dollars < -1e-9:
            final_result = 'loss'
        else:
            final_result = 'breakeven'
    else:
        final_result = result

    record = {
        'symbol': trade['symbol'],
        'entry_time': trade['entry_time'],
        'exit_time': exit_time,
        'direction': trade['direction'],
        'entry_price': trade['entry_price'],
        'stop_loss': trade['stop_loss'],
        'take_profit': trade['take_profit'],
        'exit_price': exit_price,
        'lot_size': closed_lots,
        'sl_pips': round(trade['sl_pips'], 2),
        'PnL_pips': round(profit_pips, 2),
        'commission_$': round(commission, 2),
        'swap_$': round(swap_dollars, 2),
        'PnL_$': round(net_dollars, 2),
        'balance_after': round(balance_after, 2),
        'result': final_result,
        'exit_reason': exit_reason,
    }
    return record, net_dollars, balance_after


def _max_consecutive(results: pd.Series, target: str) -> int:
    """Return longest consecutive streak of `target` in a result series."""
    best = current = 0
    for val in results:
        if val == target:
            current += 1
            if current > best:
                best = current
        else:
            current = 0
    return best


def summarize_backtest(
    df_trades: pd.DataFrame,
    equity_curve: pd.DataFrame | None = None,
    initial_balance: float = ACCOUNT_BALANCE,
    skipped: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Compute standard performance, drawdown, and risk diagnostics for a backtest run."""
    skipped_map = dict(skipped or {})
    if df_trades.empty:
        return {
            'total_trades': 0,
            'closed_trades': 0,
            'open_trades': 0,
            'wins': 0,
            'losses': 0,
            'win_rate_pct': 0.0,
            'total_pnl_$': 0.0,
            'return_pct': 0.0,
            'final_balance_$': round(initial_balance, 2),
            'gross_profit_$': 0.0,
            'gross_loss_$': 0.0,
            'profit_factor': 0.0,
            'expectancy_$': 0.0,
            'avg_win_$': 0.0,
            'avg_loss_$': 0.0,
            'max_drawdown_$': 0.0,
            'max_drawdown_pct': 0.0,
            'max_consecutive_wins': 0,
            'max_consecutive_losses': 0,
            'skipped': skipped_map,
        }

    closed = df_trades[df_trades['result'].isin(['win', 'loss', 'breakeven'])]
    wins = closed[closed['result'] == 'win']
    losses = closed[closed['result'] == 'loss']

    total_pnl = float(df_trades['PnL_$'].sum())
    gross_profit = float(df_trades.loc[df_trades['PnL_$'] > 0, 'PnL_$'].sum())
    gross_loss = float(abs(df_trades.loc[df_trades['PnL_$'] < 0, 'PnL_$'].sum()))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else float('inf')

    if equity_curve is not None and not equity_curve.empty:
        eq = equity_curve['equity']
        final_balance = float(equity_curve['equity'].iloc[-1])
    else:
        eq = pd.concat([pd.Series([initial_balance]), initial_balance + df_trades['PnL_$'].cumsum()], ignore_index=True)
        final_balance = initial_balance + total_pnl

    peak = eq.cummax()
    dd_dollars = eq - peak
    max_dd_dollars = float(min(0.0, dd_dollars.min()))
    with np.errstate(divide='ignore', invalid='ignore'):
        dd_pct = np.where(peak > 0, (dd_dollars / peak) * 100.0, 0.0)
    max_dd_pct = float(min(0.0, np.min(dd_pct)))

    closed_count = len(closed)
    win_rate = (len(wins) / closed_count * 100.0) if closed_count > 0 else 0.0

    return {
        'total_trades': len(df_trades),
        'closed_trades': closed_count,
        'open_trades': int((df_trades['result'] == 'open').sum()),
        'wins': len(wins),
        'losses': len(losses),
        'win_rate_pct': round(win_rate, 2),
        'total_pnl_$': round(total_pnl, 2),
        'return_pct': round((total_pnl / initial_balance) * 100.0, 2) if initial_balance > 0 else 0.0,
        'final_balance_$': round(final_balance, 2),
        'gross_profit_$': round(gross_profit, 2),
        'gross_loss_$': round(gross_loss, 2),
        'profit_factor': profit_factor,
        'expectancy_$': round(total_pnl / len(df_trades), 2),
        'avg_win_$': round(float(wins['PnL_$'].mean()), 2) if not wins.empty else 0.0,
        'avg_loss_$': round(float(losses['PnL_$'].mean()), 2) if not losses.empty else 0.0,
        'max_drawdown_$': round(max_dd_dollars, 2),
        'max_drawdown_pct': round(max_dd_pct, 2),
        'max_consecutive_wins': _max_consecutive(closed['result'], 'win'),
        'max_consecutive_losses': _max_consecutive(closed['result'], 'loss'),
        'skipped': skipped_map,
    }


def split_in_out_sample(
    df_trades: pd.DataFrame,
    price_data: pd.DataFrame,
    split_ratio: float = 0.6,
    initial_balance: float = ACCOUNT_BALANCE,
) -> tuple[pd.Timestamp | None, dict[str, Any], dict[str, Any]]:
    """Split trades chronologically by bar timeline into in-sample and out-of-sample summaries."""
    if price_data.empty or not (0.0 < split_ratio < 1.0):
        empty_sum = summarize_backtest(pd.DataFrame(columns=TRADE_COLUMNS), initial_balance=initial_balance)
        return None, empty_sum, empty_sum

    times = pd.to_datetime(price_data['time']).sort_values().reset_index(drop=True)
    split_idx = min(max(int(len(times) * split_ratio), 1), len(times) - 1)
    split_time = times.iloc[split_idx]

    if df_trades.empty:
        empty_sum = summarize_backtest(df_trades, initial_balance=initial_balance)
        return split_time, empty_sum, empty_sum

    entry_times = pd.to_datetime(df_trades['entry_time'])
    is_trades = df_trades[entry_times < split_time].reset_index(drop=True)
    oos_trades = df_trades[entry_times >= split_time].reset_index(drop=True)
    return (
        split_time,
        summarize_backtest(is_trades, initial_balance=initial_balance),
        summarize_backtest(oos_trades, initial_balance=initial_balance),
    )


def _try_open_trade(
    sig_row: pd.Series,
    bar: pd.Series,
    bar_idx: int,
    symbol: str,
    spec: dict[str, Any],
    spread: float,
    slippage: float,
    balance: float,
    open_trades: list[dict[str, Any]],
    last_loss_exit_bar: dict[str, int],
    cfg: BacktestConfig,
    skipped: dict[str, int],
    cross_quote_rate: float | None = None,
    use_bar_open_entry: bool = False,
    signal_atr: float | None = None,
) -> dict[str, Any] | None:
    """Validate risk/concurrency/cooldown constraints and build a new open trade dictionary."""
    if balance <= 0:
        skipped['account_blown'] += 1
        return None

    direction = sig_row.get('direction')
    if direction not in {'long', 'short'}:
        skipped['invalid_direction'] += 1
        return None

    sym_open = [t for t in open_trades if t['symbol'] == symbol]
    if len(sym_open) >= cfg.max_concurrent_trades:
        skipped['max_concurrent'] += 1
        return None

    if not cfg.allow_opposite_overlap and any(t['direction'] != direction for t in sym_open):
        skipped['opposite_open'] += 1
        return None

    if bar_idx - last_loss_exit_bar[direction] <= cfg.cooldown_bars:
        skipped['cooldown'] += 1
        return None

    if use_bar_open_entry:
        raw_px = float(bar['open'])
    else:
        sig_close = sig_row.get('close', np.nan)
        raw_px = float(bar['close']) if pd.isna(sig_close) else float(sig_close)

    entry_price = raw_px + spread + slippage if direction == 'long' else raw_px - slippage
    if entry_price <= 0:
        skipped['invalid_sl_tp'] += 1
        return None

    bar_atr = float(signal_atr) if signal_atr is not None else float(bar['_atr'])
    sl_tp = _compute_sl_tp(direction, entry_price, bar_atr, sig_row, cfg)
    if sl_tp is None:
        skipped['invalid_sl_tp'] += 1
        return None
    sl, tp = sl_tp

    pip_size = spec['pip_size']
    sl_pips = abs(entry_price - sl) / pip_size
    pip_val = _pip_value_at_bar(spec, entry_price, cross_quote_rate=cross_quote_rate)
    sizing_balance = balance if cfg.compound_balance else cfg.initial_balance
    lot_size = _calculate_lot_size(
        risk_amount=sizing_balance * cfg.risk_pct,
        sl_pips=sl_pips,
        pip_value=pip_val,
        spec=spec,
        max_risk_overage=cfg.max_risk_overage,
    )
    if lot_size is None:
        skipped['risk_too_high'] += 1
        return None

    bar_time = bar['time']
    return {
        'symbol': symbol,
        'entry_time': bar_time,
        'entry_bar_idx': bar_idx,
        'direction': direction,
        'entry_price': entry_price,
        'stop_loss': sl,
        'take_profit': tp,
        'initial_risk_dist': abs(entry_price - sl),
        'best_price': entry_price,
        'partial_done': False,
        'sl_moved': None,
        'lot_size': lot_size,
        'min_lot': spec['min_lot'],
        'lot_step': spec['lot_step'],
        'sl_pips': sl_pips,
        'pip_value': pip_val,
        'pip_size': pip_size,
        'swap_dollars': 0.0,
        'last_rollover_day': (bar_time - pd.Timedelta(hours=cfg.rollover_utc_hour)).date(),
        'currencies': _symbol_currencies(symbol),
    }


def _process_trade_bar(
    trade: dict[str, Any],
    bar: pd.Series,
    bar_idx: int,
    cur_time: pd.Timestamp,
    cur_spread: float,
    slippage: float,
    pip_size: float,
    cfg: BacktestConfig,
    balance: float,
    closed_trades: list[dict[str, Any]],
    last_loss_exit_bar: dict[str, int],
    subbar_df: pd.DataFrame | None = None,
    subbar_fetcher: Callable[[pd.Timestamp, pd.Timestamp], pd.DataFrame] | None = None,
    is_entry_bar: bool = False,
) -> tuple[bool, float]:
    """
    Process a single bar for an open trade: swaps, hard SL/TP, partial scale-out +
    breakeven, momentum/structure early exits, and causal trailing-stop updates.
    Returns (still_open, updated_balance).
    """
    if not is_entry_bar:
        _accrue_swap(trade, cur_time, cfg)

    # 1. Check hard SL/TP hit (disable open-gap check on the entry bar itself).
    exit_info = _resolve_bar_exit(
        trade, bar, cur_spread, slippage,
        check_open_gap=not is_entry_bar, subbar_df=subbar_df, subbar_fetcher=subbar_fetcher,
    )
    if exit_info is not None:
        exit_price, _, exit_reason = exit_info
        if exit_reason == 'sl' and trade.get('sl_moved') == 'be':
            exit_reason = 'be_sl'
        elif exit_reason == 'sl' and trade.get('sl_moved') == 'trail':
            exit_reason = 'trail_sl'

        commission = cfg.commission_per_lot * trade['lot_size']
        record, pnl_dollars, balance = _finalize_trade_record(
            trade=trade, exit_time=cur_time, exit_price=exit_price,
            result=None, exit_reason=exit_reason, pip_size=pip_size,
            commission=commission, balance_before=balance,
        )
        if pnl_dollars < -1e-9:
            last_loss_exit_bar[trade['direction']] = bar_idx
        closed_trades.append(record)
        return False, balance

    is_long = trade['direction'] == 'long'
    mult = 1.0 if is_long else -1.0
    fav_px = float(bar['high']) if is_long else float(bar['low']) + cur_spread
    risk_dist = trade['initial_risk_dist']

    # 2. Partial scale-out and/or breakeven trigger (SL takes effect from next bar onward).
    if cfg.partial_tp_r is not None and not trade['partial_done'] and risk_dist > 0:
        partial_target = trade['entry_price'] + mult * risk_dist * cfg.partial_tp_r
        if mult * (fav_px - partial_target) >= 0:
            trade['partial_done'] = True
            orig_lots = trade['lot_size']
            close_lots = round(
                math.floor((orig_lots * cfg.partial_tp_fraction / trade['lot_step']) + 1e-9) * trade['lot_step'],
                8,
            )
            if close_lots >= trade['min_lot'] and round(orig_lots - close_lots, 8) >= trade['min_lot']:
                partial_swap = trade['swap_dollars'] * (close_lots / orig_lots)
                trade['swap_dollars'] -= partial_swap
                commission = cfg.commission_per_lot * close_lots
                record, _, balance = _finalize_trade_record(
                    trade=trade, exit_time=cur_time, exit_price=partial_target,
                    result=None, exit_reason='partial_tp', pip_size=pip_size,
                    commission=commission, balance_before=balance,
                    lot_override=close_lots, swap_override=partial_swap,
                )
                closed_trades.append(record)
                trade['lot_size'] = round(orig_lots - close_lots, 8)

            if cfg.move_to_be_on_partial and mult * (trade['entry_price'] - trade['stop_loss']) > 0:
                trade['stop_loss'] = trade['entry_price']
                trade['sl_moved'] = 'be'

    if cfg.breakeven_r is not None and trade['sl_moved'] is None and risk_dist > 0:
        be_target = trade['entry_price'] + mult * risk_dist * cfg.breakeven_r
        if mult * (fav_px - be_target) >= 0 and mult * (trade['entry_price'] - trade['stop_loss']) > 0:
            trade['stop_loss'] = trade['entry_price']
            trade['sl_moved'] = 'be'

    # 3. Momentum / structure / stagnation early exits at bar close.
    close_exit_px = float(bar['close']) if is_long else float(bar['close']) + cur_spread
    bars_held = bar_idx - trade['entry_bar_idx']
    if not is_entry_bar and bars_held >= cfg.min_hold_bars_for_early_exit:
        early_reason = None
        if cfg.exit_on_ema_cross:
            ema21 = bar.get('_ema21', np.nan)
            if np.isfinite(ema21) and (
                (is_long and float(bar['close']) < float(ema21))
                or (not is_long and float(bar['close']) > float(ema21))
            ):
                early_reason = 'ema_exit'

        if early_reason is None and cfg.exit_on_h4_flip:
            h4_against = bool(bar.get('_h4_down', False)) if is_long else bool(bar.get('_h4_up', False))
            if h4_against:
                early_reason = 'h4_flip_exit'

        if early_reason is None and cfg.max_hold_bars is not None and bars_held >= cfg.max_hold_bars and risk_dist > 0:
            unrealized_r = mult * (close_exit_px - trade['entry_price']) / risk_dist
            if unrealized_r < cfg.stagnation_min_r:
                early_reason = 'time_stop'

        if early_reason is not None:
            commission = cfg.commission_per_lot * trade['lot_size']
            record, pnl_dollars, balance = _finalize_trade_record(
                trade=trade, exit_time=cur_time, exit_price=close_exit_px,
                result=None, exit_reason=early_reason, pip_size=pip_size,
                commission=commission, balance_before=balance,
            )
            if pnl_dollars < -1e-9:
                last_loss_exit_bar[trade['direction']] = bar_idx
            closed_trades.append(record)
            return False, balance

    # 4. Update best price & ratchet trailing stop (effective from next bar onward).
    if is_long:
        trade['best_price'] = max(trade['best_price'], float(bar['high']))
    else:
        trade['best_price'] = min(trade['best_price'], float(bar['low']) + cur_spread)

    if (cfg.trail_atr_mult is not None or cfg.trail_swing) and risk_dist > 0:
        peak_r = mult * (trade['best_price'] - trade['entry_price']) / risk_dist
        if peak_r >= cfg.trail_activation_r:
            candidates: list[float] = []
            bar_atr = float(bar.get('_atr', np.nan))
            if cfg.trail_atr_mult is not None and np.isfinite(bar_atr) and bar_atr > 0:
                cand_atr = trade['best_price'] - mult * cfg.trail_atr_mult * bar_atr
                if mult * (close_exit_px - cand_atr) > 0:
                    candidates.append(cand_atr)

            if cfg.trail_swing:
                sw_col = '_last_ll' if is_long else '_last_hh'
                cand_sw = float(bar.get(sw_col, np.nan))
                if np.isfinite(cand_sw) and mult * (close_exit_px - cand_sw) > 0:
                    candidates.append(cand_sw)

            for cand in candidates:
                if mult * (cand - trade['stop_loss']) > 0:
                    trade['stop_loss'] = cand
                    trade['sl_moved'] = 'trail'

    return True, balance


def _close_open_at_end(
    open_trades: list[dict[str, Any]],
    last_bar_by_symbol: dict[str, pd.Series],
    spread_by_symbol: dict[str, float],
    config_by_symbol: dict[str, BacktestConfig],
    balance: float,
    closed_trades: list[dict[str, Any]],
    equity_rows: list[dict[str, Any]],
) -> float:
    """Mark any remaining open positions to market at each symbol's final bar."""
    for trade in open_trades:
        sym = trade['symbol']
        last_bar = last_bar_by_symbol[sym]
        cfg = config_by_symbol[sym]
        spread = _effective_spread(spread_by_symbol[sym], last_bar['time'], cfg)
        is_long = trade['direction'] == 'long'
        mark_px = float(last_bar['close']) if is_long else float(last_bar['close']) + spread
        commission = cfg.commission_per_lot * trade['lot_size']
        record, _, balance = _finalize_trade_record(
            trade=trade,
            exit_time=last_bar['time'],
            exit_price=mark_px,
            result='open',
            exit_reason='end_of_data',
            pip_size=trade['pip_size'],
            commission=commission,
            balance_before=balance,
        )
        closed_trades.append(record)

    if equity_rows:
        equity_rows[-1]['balance'] = round(balance, 2)
        equity_rows[-1]['equity'] = round(balance, 2)
        equity_rows[-1]['open_positions'] = 0
    return balance


def _new_skipped_counter() -> dict[str, int]:
    return {
        'missing_bar': 0,
        'invalid_direction': 0,
        'max_concurrent': 0,
        'opposite_open': 0,
        'portfolio_max_concurrent': 0,
        'currency_exposure': 0,
        'cooldown': 0,
        'invalid_sl_tp': 0,
        'risk_too_high': 0,
        'account_blown': 0,
    }


def _empty_result(
    symbol: str,
    initial_balance: float,
    skipped: dict[str, int],
    output_path: str | None,
) -> BacktestResult:
    empty_trades = pd.DataFrame(columns=TRADE_COLUMNS)
    empty_eq = pd.DataFrame(columns=['time', 'balance', 'equity', 'open_positions'])
    summary = summarize_backtest(empty_trades, empty_eq, initial_balance, skipped)
    empty_trades.attrs['summary'] = summary
    empty_trades.attrs['equity_curve'] = empty_eq
    if output_path:
        os.makedirs(output_path, exist_ok=True)
        empty_trades.to_csv(os.path.join(output_path, f"{symbol}_trades.csv"), index=False)
    return BacktestResult(empty_trades, empty_eq, summary, skipped)


def run_backtest(
    signals: pd.DataFrame,
    price_data: pd.DataFrame,
    symbol: str,
    atr_series: pd.Series | None = None,
    config: BacktestConfig | None = None,
    output_path: str | None = 'reports/',
    quote_rate_series: pd.Series | None = None,
    subbar_data: pd.DataFrame | None = None,
    subbar_fetcher: Callable[[pd.Timestamp, pd.Timestamp], pd.DataFrame] | None = None,
    h4_data: pd.DataFrame | None = None,
) -> BacktestResult:
    """
    Run a causal, bar-by-bar backtest enforcing concurrency limits, bar-based loss
    cooldowns, spread/rollover/slippage/commission/swap costs, and dynamic exits.
    """
    cfg = config or BacktestConfig()
    if cfg.sl_tp_mode not in {'atr', 'signal'}:
        raise ValueError(f"Unsupported sl_tp_mode: {cfg.sl_tp_mode!r}")

    skipped = _new_skipped_counter()
    if price_data.empty or signals.empty:
        return _empty_result(symbol, cfg.initial_balance, skipped, output_path)

    df_price = _align_price_and_atr(
        price_data, atr_series, cfg.atr_period,
        h4_data=h4_data, swing_lookback=cfg.swing_lookback,
    )
    spec = _resolve_instrument_spec(symbol, cfg.spread_pips, cfg.use_mt5_specs)
    pip_size = spec['pip_size']
    base_spread = spec['spread_pips'] * pip_size
    slippage = cfg.slippage_pips * pip_size
    quote_rates = _build_quote_rate_lookup(quote_rate_series, df_price['time'])

    time_to_idx = {ts: idx for idx, ts in enumerate(df_price['time'])}
    signals_by_bar: dict[int, list[pd.Series]] = {}
    sig_df = signals.copy()
    sig_df['time'] = pd.to_datetime(sig_df['time']).dt.as_unit('ns')
    sig_df = sig_df.sort_values('time')

    for _, sig_row in sig_df.iterrows():
        bar_idx = time_to_idx.get(sig_row['time'])
        if bar_idx is None:
            skipped['missing_bar'] += 1
            continue
        signals_by_bar.setdefault(bar_idx, []).append(sig_row)

    balance = float(cfg.initial_balance)
    open_trades: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    equity_rows: list[dict[str, Any]] = []
    last_loss_exit_bar = {'long': -cfg.cooldown_bars - 1, 'short': -cfg.cooldown_bars - 1}
    pending_signals: list[tuple[pd.Series, float]] = []

    total_bars = len(df_price)
    for bar_idx in range(total_bars):
        bar = df_price.iloc[bar_idx]
        bar_time = bar['time']
        cur_spread = _effective_spread(base_spread, bar_time, cfg)

        # 1. Process exits & dynamic management for trades opened on earlier bars.
        still_open: list[dict[str, Any]] = []
        for trade in open_trades:
            keep, balance = _process_trade_bar(
                trade=trade, bar=bar, bar_idx=bar_idx, cur_time=bar_time,
                cur_spread=cur_spread, slippage=slippage, pip_size=pip_size,
                cfg=cfg, balance=balance, closed_trades=closed_trades,
                last_loss_exit_bar=last_loss_exit_bar,
                subbar_df=subbar_data, subbar_fetcher=subbar_fetcher,
                is_entry_bar=False,
            )
            if keep:
                still_open.append(trade)
        open_trades = still_open

        # 2. If enter_on_next_open=True, execute signals generated on the previous bar's close.
        if cfg.enter_on_next_open and pending_signals:
            cross_rate = float(quote_rates.iloc[bar_idx]) if quote_rates is not None and not pd.isna(quote_rates.iloc[bar_idx]) else None
            for sig_row, sig_atr in pending_signals:
                new_trade = _try_open_trade(
                    sig_row=sig_row, bar=bar, bar_idx=bar_idx, symbol=symbol, spec=spec,
                    spread=cur_spread, slippage=slippage, balance=balance,
                    open_trades=open_trades, last_loss_exit_bar=last_loss_exit_bar,
                    cfg=cfg, skipped=skipped, cross_quote_rate=cross_rate,
                    use_bar_open_entry=True, signal_atr=sig_atr,
                )
                if new_trade is not None:
                    keep, balance = _process_trade_bar(
                        trade=new_trade, bar=bar, bar_idx=bar_idx, cur_time=bar_time,
                        cur_spread=cur_spread, slippage=slippage, pip_size=pip_size,
                        cfg=cfg, balance=balance, closed_trades=closed_trades,
                        last_loss_exit_bar=last_loss_exit_bar,
                        subbar_df=subbar_data, subbar_fetcher=subbar_fetcher,
                        is_entry_bar=True,
                    )
                    if keep:
                        open_trades.append(new_trade)
            pending_signals = []

        # 3. Record bar-close mark-to-market equity.
        unrealized = 0.0
        for trade in open_trades:
            is_long = trade['direction'] == 'long'
            mark_px = float(bar['close']) if is_long else float(bar['close']) + cur_spread
            mult = 1.0 if is_long else -1.0
            unrealized += (mult * (mark_px - trade['entry_price']) / pip_size) * trade['pip_value'] * trade['lot_size'] + trade['swap_dollars']

        equity_rows.append({
            'time': bar_time,
            'balance': round(balance, 2),
            'equity': round(balance + unrealized, 2),
            'open_positions': len(open_trades),
        })

        # 4. Process or queue signals triggered at this bar's close.
        if bar_idx >= total_bars - 1 or bar_idx not in signals_by_bar:
            continue

        if cfg.enter_on_next_open:
            pending_signals = [(r, float(bar['_atr'])) for r in signals_by_bar[bar_idx]]
            continue

        cross_rate = float(quote_rates.iloc[bar_idx]) if quote_rates is not None and not pd.isna(quote_rates.iloc[bar_idx]) else None
        for sig_row in signals_by_bar[bar_idx]:
            new_trade = _try_open_trade(
                sig_row=sig_row, bar=bar, bar_idx=bar_idx, symbol=symbol, spec=spec,
                spread=cur_spread, slippage=slippage, balance=balance,
                open_trades=open_trades, last_loss_exit_bar=last_loss_exit_bar,
                cfg=cfg, skipped=skipped, cross_quote_rate=cross_rate,
                use_bar_open_entry=False,
            )
            if new_trade is not None:
                open_trades.append(new_trade)

    if cfg.close_open_at_end and open_trades:
        _close_open_at_end(
            open_trades, {symbol: df_price.iloc[-1]}, {symbol: base_spread}, {symbol: cfg},
            balance, closed_trades, equity_rows,
        )

    df_trades = pd.DataFrame(closed_trades, columns=TRADE_COLUMNS)
    df_equity = pd.DataFrame(equity_rows)
    summary = summarize_backtest(df_trades, df_equity, cfg.initial_balance, skipped)
    df_trades.attrs['summary'] = summary
    df_trades.attrs['equity_curve'] = df_equity

    if output_path:
        os.makedirs(output_path, exist_ok=True)
        csv_file = os.path.join(output_path, f"{symbol}_trades.csv")
        df_trades.to_csv(csv_file, index=False)
        print(f"📤 Exported trades to {csv_file}")

    return BacktestResult(df_trades, df_equity, summary, skipped)


def run_portfolio_backtest(
    symbol_inputs: dict[str, dict[str, Any]],
    config: BacktestConfig | None = None,
    max_portfolio_concurrent: int = 3,
    max_currency_exposure: int | None = 2,
    output_path: str | None = 'reports/',
) -> BacktestResult:
    """
    Simulate all symbols on one shared account balance and equity curve, enforcing
    portfolio-wide concurrency and currency-correlation exposure caps.
    """
    base_cfg = config or BacktestConfig()
    skipped = _new_skipped_counter()
    if not symbol_inputs:
        return _empty_result('portfolio', base_cfg.initial_balance, skipped, output_path)

    prepared: dict[str, dict[str, Any]] = {}
    all_times: set[pd.Timestamp] = set()

    for sym, data in symbol_inputs.items():
        price_data = data['price_data']
        signals = data['signals']
        if price_data.empty:
            continue
        sym_cfg = data.get('config') or base_cfg
        df_price = _align_price_and_atr(
            price_data, data.get('atr_series'), sym_cfg.atr_period,
            h4_data=data.get('h4_data'), swing_lookback=sym_cfg.swing_lookback,
        )
        spec = _resolve_instrument_spec(sym, sym_cfg.spread_pips, sym_cfg.use_mt5_specs)
        pip_size = spec['pip_size']
        base_spread = spec['spread_pips'] * pip_size
        slippage = sym_cfg.slippage_pips * pip_size
        quote_rates = _build_quote_rate_lookup(data.get('quote_rate_series'), df_price['time'])

        time_to_idx = {ts: idx for idx, ts in enumerate(df_price['time'])}
        signals_by_idx: dict[int, list[pd.Series]] = {}
        if not signals.empty:
            sig_df = signals.copy()
            sig_df['time'] = pd.to_datetime(sig_df['time']).dt.as_unit('ns')
            for _, srow in sig_df.sort_values('time').iterrows():
                bidx = time_to_idx.get(srow['time'])
                if bidx is None:
                    skipped['missing_bar'] += 1
                else:
                    signals_by_idx.setdefault(bidx, []).append(srow)

        all_times.update(df_price['time'])
        prepared[sym] = {
            'df': df_price,
            'cfg': sym_cfg,
            'spec': spec,
            'pip_size': pip_size,
            'base_spread': base_spread,
            'slippage': slippage,
            'quote_rates': quote_rates,
            'time_to_idx': time_to_idx,
            'signals_by_idx': signals_by_idx,
            'subbar_data': data.get('subbar_data'),
            'subbar_fetcher': data.get('subbar_fetcher'),
            'last_loss_bar': {'long': -sym_cfg.cooldown_bars - 1, 'short': -sym_cfg.cooldown_bars - 1},
            'pending': [],
            'last_bar': df_price.iloc[0],
        }

    if not prepared:
        return _empty_result('portfolio', base_cfg.initial_balance, skipped, output_path)

    balance = float(base_cfg.initial_balance)
    open_trades: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    equity_rows: list[dict[str, Any]] = []

    for cur_time in sorted(all_times):
        # 1. Process exits & dynamic management on any symbol that has a bar at cur_time.
        still_open: list[dict[str, Any]] = []
        for trade in open_trades:
            sym = trade['symbol']
            p = prepared[sym]
            bidx = p['time_to_idx'].get(cur_time)
            if bidx is None:
                still_open.append(trade)
                continue
            bar = p['df'].iloc[bidx]
            p['last_bar'] = bar
            cur_spread = _effective_spread(p['base_spread'], cur_time, p['cfg'])
            keep, balance = _process_trade_bar(
                trade=trade, bar=bar, bar_idx=bidx, cur_time=cur_time,
                cur_spread=cur_spread, slippage=p['slippage'], pip_size=p['pip_size'],
                cfg=p['cfg'], balance=balance, closed_trades=closed_trades,
                last_loss_exit_bar=p['last_loss_bar'],
                subbar_df=p['subbar_data'], subbar_fetcher=p['subbar_fetcher'],
                is_entry_bar=False,
            )
            if keep:
                still_open.append(trade)
        open_trades = still_open

        # 2. Execute pending next-open entries & evaluate new signals per symbol at cur_time.
        for sym, p in prepared.items():
            bidx = p['time_to_idx'].get(cur_time)
            if bidx is None:
                continue
            bar = p['df'].iloc[bidx]
            p['last_bar'] = bar
            sym_cfg = p['cfg']
            cur_spread = _effective_spread(p['base_spread'], cur_time, sym_cfg)
            qrates = p['quote_rates']
            cross_rate = float(qrates.iloc[bidx]) if qrates is not None and not pd.isna(qrates.iloc[bidx]) else None

            def _can_portfolio_open() -> bool:
                if len(open_trades) >= max_portfolio_concurrent:
                    skipped['portfolio_max_concurrent'] += 1
                    return False
                if max_currency_exposure is not None:
                    sym_ccys = _symbol_currencies(sym)
                    for ccy in sym_ccys:
                        active_ccy = sum(1 for t in open_trades if ccy in t['currencies'])
                        if active_ccy >= max_currency_exposure:
                            skipped['currency_exposure'] += 1
                            return False
                return True

            if sym_cfg.enter_on_next_open and p['pending']:
                for srow, sig_atr in p['pending']:
                    if not _can_portfolio_open():
                        continue
                    new_trade = _try_open_trade(
                        sig_row=srow, bar=bar, bar_idx=bidx, symbol=sym, spec=p['spec'],
                        spread=cur_spread, slippage=p['slippage'], balance=balance,
                        open_trades=open_trades, last_loss_exit_bar=p['last_loss_bar'],
                        cfg=sym_cfg, skipped=skipped, cross_quote_rate=cross_rate,
                        use_bar_open_entry=True, signal_atr=sig_atr,
                    )
                    if new_trade is not None:
                        keep, balance = _process_trade_bar(
                            trade=new_trade, bar=bar, bar_idx=bidx, cur_time=cur_time,
                            cur_spread=cur_spread, slippage=p['slippage'], pip_size=p['pip_size'],
                            cfg=sym_cfg, balance=balance, closed_trades=closed_trades,
                            last_loss_exit_bar=p['last_loss_bar'],
                            subbar_df=p['subbar_data'], subbar_fetcher=p['subbar_fetcher'],
                            is_entry_bar=True,
                        )
                        if keep:
                            open_trades.append(new_trade)
                p['pending'] = []

            if bidx < len(p['df']) - 1 and bidx in p['signals_by_idx']:
                if sym_cfg.enter_on_next_open:
                    p['pending'] = [(r, float(bar['_atr'])) for r in p['signals_by_idx'][bidx]]
                else:
                    for srow in p['signals_by_idx'][bidx]:
                        if not _can_portfolio_open():
                            continue
                        new_trade = _try_open_trade(
                            sig_row=srow, bar=bar, bar_idx=bidx, symbol=sym, spec=p['spec'],
                            spread=cur_spread, slippage=p['slippage'], balance=balance,
                            open_trades=open_trades, last_loss_exit_bar=p['last_loss_bar'],
                            cfg=sym_cfg, skipped=skipped, cross_quote_rate=cross_rate,
                            use_bar_open_entry=False,
                        )
                        if new_trade is not None:
                            open_trades.append(new_trade)

        # 3. Record shared mark-to-market equity at cur_time.
        unrealized = 0.0
        for trade in open_trades:
            p = prepared[trade['symbol']]
            bar = p['last_bar']
            cur_spread = _effective_spread(p['base_spread'], cur_time, p['cfg'])
            is_long = trade['direction'] == 'long'
            mark_px = float(bar['close']) if is_long else float(bar['close']) + cur_spread
            mult = 1.0 if is_long else -1.0
            unrealized += (mult * (mark_px - trade['entry_price']) / p['pip_size']) * trade['pip_value'] * trade['lot_size'] + trade['swap_dollars']

        equity_rows.append({
            'time': cur_time,
            'balance': round(balance, 2),
            'equity': round(balance + unrealized, 2),
            'open_positions': len(open_trades),
        })

    if base_cfg.close_open_at_end and open_trades:
        _close_open_at_end(
            open_trades,
            {s: p['df'].iloc[-1] for s, p in prepared.items()},
            {s: p['base_spread'] for s, p in prepared.items()},
            {s: p['cfg'] for s, p in prepared.items()},
            balance,
            closed_trades,
            equity_rows,
        )

    df_trades = pd.DataFrame(closed_trades, columns=TRADE_COLUMNS)
    df_equity = pd.DataFrame(equity_rows)
    summary = summarize_backtest(df_trades, df_equity, base_cfg.initial_balance, skipped)
    df_trades.attrs['summary'] = summary
    df_trades.attrs['equity_curve'] = df_equity

    if output_path:
        os.makedirs(output_path, exist_ok=True)
        csv_file = os.path.join(output_path, "portfolio_trades.csv")
        df_trades.to_csv(csv_file, index=False)
        print(f"📤 Exported shared portfolio trades to {csv_file}")

    return BacktestResult(df_trades, df_equity, summary, skipped)


def backtest_signals(
    signals: pd.DataFrame,
    price_data: pd.DataFrame,
    symbol: str,
    atr_series: pd.Series | None = None,
    rr_ratio: float = 2.0,
    stop_atr: float = 1.0,
    output_path: str | None = 'reports/',
    *,
    initial_balance: float = ACCOUNT_BALANCE,
    risk_pct: float = RISK_PCT,
    cooldown_bars: int = COOLDOWN_BARS,
    max_concurrent_trades: int = 1,
    allow_opposite_overlap: bool = False,
    compound_balance: bool = True,
    sl_tp_mode: str = 'atr',
    enter_on_next_open: bool = False,
    spread_pips: float | None = None,
    rollover_spread_mult: float = 1.0,
    slippage_pips: float = 0.0,
    commission_per_lot: float = 0.0,
    swap_per_lot_long: float = 0.0,
    swap_per_lot_short: float = 0.0,
    max_risk_overage: float = 1.25,
    close_open_at_end: bool = True,
    use_mt5_specs: bool = True,
    quote_rate_series: pd.Series | None = None,
    subbar_data: pd.DataFrame | None = None,
    subbar_fetcher: Callable[[pd.Timestamp, pd.Timestamp], pd.DataFrame] | None = None,
    h4_data: pd.DataFrame | None = None,
    breakeven_r: float | None = None,
    partial_tp_r: float | None = None,
    partial_tp_fraction: float = 0.5,
    move_to_be_on_partial: bool = True,
    trail_atr_mult: float | None = None,
    trail_swing: bool = False,
    trail_activation_r: float = 1.0,
    swing_lookback: int = 5,
    exit_on_ema_cross: bool = False,
    exit_on_h4_flip: bool = False,
    max_hold_bars: int | None = None,
    stagnation_min_r: float = 0.5,
    min_hold_bars_for_early_exit: int = 1,
) -> pd.DataFrame:
    """Backward-compatible wrapper around `run_backtest` returning the trades DataFrame."""
    config = BacktestConfig(
        initial_balance=initial_balance,
        risk_pct=risk_pct,
        rr_ratio=rr_ratio,
        stop_atr=stop_atr,
        cooldown_bars=cooldown_bars,
        max_concurrent_trades=max_concurrent_trades,
        allow_opposite_overlap=allow_opposite_overlap,
        compound_balance=compound_balance,
        sl_tp_mode=sl_tp_mode,
        enter_on_next_open=enter_on_next_open,
        spread_pips=spread_pips,
        rollover_spread_mult=rollover_spread_mult,
        slippage_pips=slippage_pips,
        commission_per_lot=commission_per_lot,
        swap_per_lot_long=swap_per_lot_long,
        swap_per_lot_short=swap_per_lot_short,
        max_risk_overage=max_risk_overage,
        close_open_at_end=close_open_at_end,
        use_mt5_specs=use_mt5_specs,
        breakeven_r=breakeven_r,
        partial_tp_r=partial_tp_r,
        partial_tp_fraction=partial_tp_fraction,
        move_to_be_on_partial=move_to_be_on_partial,
        trail_atr_mult=trail_atr_mult,
        trail_swing=trail_swing,
        trail_activation_r=trail_activation_r,
        swing_lookback=swing_lookback,
        exit_on_ema_cross=exit_on_ema_cross,
        exit_on_h4_flip=exit_on_h4_flip,
        max_hold_bars=max_hold_bars,
        stagnation_min_r=stagnation_min_r,
        min_hold_bars_for_early_exit=min_hold_bars_for_early_exit,
    )
    return run_backtest(
        signals=signals,
        price_data=price_data,
        symbol=symbol,
        atr_series=atr_series,
        config=config,
        output_path=output_path,
        quote_rate_series=quote_rate_series,
        subbar_data=subbar_data,
        subbar_fetcher=subbar_fetcher,
        h4_data=h4_data,
    ).trades
