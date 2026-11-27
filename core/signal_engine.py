"""
Multi-timeframe confluence trading strategy (SMC-style, strictly causal).

All H1 indicators, D1 trend/slope bias, H4 EMA trend alignment, and H4
support/resistance levels are aligned strictly by completed-bar timestamps so
no signal ever peeks at future data. Proximity checks default to ATR multiples
so thresholds scale consistently across FX, Metals, Indices, and Crypto.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


SIGNAL_COLUMNS = [
    'time',
    'close',
    'direction',
    'score',
    'atr',
    'adx',
    'stop_level',
    'tp_level',
    'risk_reward',
]


def get_session_params(symbol: str) -> dict[str, int | bool]:
    """Return asset-class appropriate UTC trading session filters for a symbol."""
    clean = symbol.upper().rstrip('M._')
    if clean.startswith(('BTC', 'ETH', 'SOL')):
        return {'apply_session_filter': False, 'session_start_utc': 0, 'session_end_utc': 23}
    if clean.startswith(('US500', 'US30', 'NAS100', 'USTEC')):
        # US cash / NY overlap hours (UTC)
        return {'apply_session_filter': True, 'session_start_utc': 13, 'session_end_utc': 19}
    # FX & Metals: Asian-London window excluding 12:00 UTC pre-NY macro spike
    return {'apply_session_filter': True, 'session_start_utc': 3, 'session_end_utc': 11}


def compute_adx(
    high: pd.Series,
    low: pd.Series,
    atr: pd.Series,
    period: int = 14,
) -> pd.Series:
    """Compute causal Wilder Average Directional Index (ADX) using precomputed ATR."""
    if high.empty:
        return pd.Series(dtype=float)

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=high.index,
        dtype=float,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=low.index,
        dtype=float,
    )

    atr_safe = atr.replace(0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr_safe
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr_safe
    di_sum = (plus_di + minus_di).replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    return dx.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def _prepare_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    """Validate, sort chronologically, and filter positive OHLC bars."""
    if df.empty:
        return df.copy()
    out = df.copy()
    out['time'] = pd.to_datetime(out['time']).dt.as_unit('ns')
    price_cols = ['open', 'high', 'low', 'close']
    valid_mask = (out[price_cols] > 0).all(axis=1) & (out['high'] >= out['low'])
    out = out[valid_mask].sort_values('time').drop_duplicates(subset=['time'], keep='last')
    return out.reset_index(drop=True)


def _detect_confirmed_swings(
    high: pd.Series,
    low: pd.Series,
    lookback: int,
) -> tuple[pd.Series, pd.Series]:
    """
    Detect strict swing highs/lows across the full [i - lookback, i + lookback]
    window and shift each pivot forward by `lookback` bars to its confirmation time.
    """
    if len(high) < 2 * lookback + 1 or lookback < 1:
        nan_series = pd.Series(np.nan, index=high.index, dtype=float)
        return nan_series, nan_series.copy()

    is_swing_high = pd.Series(True, index=high.index)
    is_swing_low = pd.Series(True, index=low.index)

    for offset in range(1, lookback + 1):
        is_swing_high &= (high > high.shift(offset)) & (high > high.shift(-offset))
        is_swing_low &= (low < low.shift(offset)) & (low < low.shift(-offset))

    swing_high_confirmed = high.where(is_swing_high).shift(lookback)
    swing_low_confirmed = low.where(is_swing_low).shift(lookback)
    return swing_high_confirmed, swing_low_confirmed


def _align_d1_bias(
    df_h1: pd.DataFrame,
    df_d1: pd.DataFrame,
    require_d1_slope: bool = True,
    d1_slope_bars: int = 3,
) -> tuple[pd.Series, pd.Series]:
    """Align previous completed D1 EMA21 trend & slope bias onto H1 bars via merge_asof."""
    if df_d1.empty or df_h1.empty:
        false_s = pd.Series(False, index=df_h1.index)
        return false_s, false_s.copy()

    d1 = _prepare_ohlc(df_d1)
    if d1.empty:
        false_s = pd.Series(False, index=df_h1.index)
        return false_s, false_s.copy()

    d1['ema21_d1'] = d1['close'].ewm(span=21, adjust=False).mean()
    raw_up = d1['close'] > d1['ema21_d1']
    raw_down = d1['close'] < d1['ema21_d1']
    if require_d1_slope:
        raw_up = raw_up & (d1['ema21_d1'] > d1['ema21_d1'].shift(d1_slope_bars))
        raw_down = raw_down & (d1['ema21_d1'] < d1['ema21_d1'].shift(d1_slope_bars))

    # Shift by 1 so H1 bars only see yesterday's completed D1 close.
    d1['bias_up'] = raw_up.shift(1).eq(True)
    d1['bias_down'] = raw_down.shift(1).eq(True)

    merged = pd.merge_asof(
        df_h1[['time']],
        d1[['time', 'bias_up', 'bias_down']],
        on='time',
        direction='backward',
    )
    return merged['bias_up'].eq(True).reset_index(drop=True), merged['bias_down'].eq(True).reset_index(drop=True)


def _align_h4_trend(df_h1: pd.DataFrame, df_h4: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Align completed H4 EMA21 trend onto H1 bars strictly after H4 bar close (open + 4h)."""
    if df_h4.empty or df_h1.empty:
        false_s = pd.Series(False, index=df_h1.index)
        return false_s, false_s.copy()

    h4 = _prepare_ohlc(df_h4)
    if h4.empty:
        false_s = pd.Series(False, index=df_h1.index)
        return false_s, false_s.copy()

    h4['ema21_h4'] = h4['close'].ewm(span=21, adjust=False).mean()
    h4['h4_up'] = h4['close'] > h4['ema21_h4']
    h4['h4_down'] = h4['close'] < h4['ema21_h4']
    h4['avail_time'] = (h4['time'] + pd.Timedelta(hours=4)).dt.as_unit('ns')

    merged = pd.merge_asof(
        df_h1[['time']],
        h4[['avail_time', 'h4_up', 'h4_down']].sort_values('avail_time'),
        left_on='time',
        right_on='avail_time',
        direction='backward',
    )
    return merged['h4_up'].eq(True).reset_index(drop=True), merged['h4_down'].eq(True).reset_index(drop=True)


detect_confirmed_swings = _detect_confirmed_swings
align_h4_trend = _align_h4_trend


def _cluster_sr_chronological(
    times: np.ndarray,
    levels: np.ndarray,
    tolerances: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Cluster S/R levels chronologically using per-pivot tolerance so future pivots never alter earlier zones."""
    kept_times: list[np.datetime64] = []
    kept_levels: list[float] = []
    for ts, lvl, tol in zip(times, levels, tolerances):
        if lvl <= 0 or np.isnan(lvl):
            continue
        tol_val = float(tol) if np.isfinite(tol) and tol > 0 else 0.0
        if not any(abs(lvl - prev) <= tol_val for prev in kept_levels):
            kept_times.append(ts)
            kept_levels.append(float(lvl))
    if not kept_levels:
        return np.array([], dtype='datetime64[ns]'), np.array([], dtype=float)
    return np.array(kept_times, dtype='datetime64[ns]'), np.array(kept_levels, dtype=float)


def _compute_causal_h4_sr(
    df_h1: pd.DataFrame,
    df_h4: pd.DataFrame,
    sr_swing_lookback: int,
    sr_atr_mult: float,
    sr_cluster_atr_mult: float,
    sr_proximity_pct: float | None = None,
    sr_cluster_pct: float | None = None,
) -> tuple[pd.Series, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """
    Extract causal H4 support/resistance pivots using confirmation timestamps
    (confirming H4 bar close = open + 4h) and compute `near_sr` for H1 bars.
    """
    empty_sr = (
        np.array([], dtype='datetime64[ns]'),
        np.array([], dtype=float),
        np.array([], dtype='datetime64[ns]'),
        np.array([], dtype=float),
    )
    if df_h4.empty or df_h1.empty:
        return pd.Series(False, index=df_h1.index), empty_sr

    h4 = _prepare_ohlc(df_h4)
    if len(h4) < 2 * sr_swing_lookback + 1:
        return pd.Series(False, index=df_h1.index), empty_sr

    prev_h4_close = h4['close'].shift(1)
    h4_tr = pd.concat(
        [
            h4['high'] - h4['low'],
            (h4['high'] - prev_h4_close).abs(),
            (h4['low'] - prev_h4_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    h4_atr = h4_tr.ewm(alpha=1.0 / 14, adjust=False).mean().to_numpy(dtype=float)

    res_confirmed, sup_confirmed = _detect_confirmed_swings(h4['high'], h4['low'], sr_swing_lookback)
    avail_time = (h4['time'] + pd.Timedelta(hours=4)).to_numpy(dtype='datetime64[ns]')

    sup_mask = sup_confirmed.notna().to_numpy()
    res_mask = res_confirmed.notna().to_numpy()

    sup_vals = sup_confirmed.to_numpy(dtype=float)[sup_mask]
    res_vals = res_confirmed.to_numpy(dtype=float)[res_mask]
    if sr_cluster_pct is not None:
        sup_tols = sup_vals * sr_cluster_pct
        res_tols = res_vals * sr_cluster_pct
    else:
        sup_tols = h4_atr[sup_mask] * sr_cluster_atr_mult
        res_tols = h4_atr[res_mask] * sr_cluster_atr_mult

    sup_times, sup_levels = _cluster_sr_chronological(avail_time[sup_mask], sup_vals, sup_tols)
    res_times, res_levels = _cluster_sr_chronological(avail_time[res_mask], res_vals, res_tols)

    h1_times = df_h1['time'].to_numpy(dtype='datetime64[ns]')
    closes = df_h1['close'].to_numpy(dtype=float)
    h1_atrs = df_h1['atr'].to_numpy(dtype=float)

    sup_end_idx = np.searchsorted(sup_times, h1_times, side='right')
    res_end_idx = np.searchsorted(res_times, h1_times, side='right')

    near_sr = np.zeros(len(df_h1), dtype=bool)
    for i in range(len(df_h1)):
        px = closes[i]
        atr_i = h1_atrs[i]
        if px <= 0:
            continue
        tol = px * sr_proximity_pct if sr_proximity_pct is not None else atr_i * sr_atr_mult
        if not np.isfinite(tol) or tol <= 0:
            continue

        se = sup_end_idx[i]
        if se > 0 and np.min(np.abs(px - sup_levels[:se])) <= tol:
            near_sr[i] = True
            continue
        re = res_end_idx[i]
        if re > 0 and np.min(np.abs(px - res_levels[:re])) <= tol:
            near_sr[i] = True

    return pd.Series(near_sr, index=df_h1.index), (sup_times, sup_levels, res_times, res_levels)


def _causal_tp_level(
    bar_time: np.datetime64,
    price: float,
    direction: str,
    sr_data: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
) -> float:
    """Return nearest causal H4 resistance above entry (long) or support below entry (short)."""
    sup_times, sup_levels, res_times, res_levels = sr_data
    if direction == 'long':
        end = int(np.searchsorted(res_times, bar_time, side='right'))
        if end == 0:
            return np.nan
        candidates = res_levels[:end]
        valid = candidates[candidates > price]
    else:
        end = int(np.searchsorted(sup_times, bar_time, side='right'))
        if end == 0:
            return np.nan
        candidates = sup_levels[:end]
        valid = candidates[candidates < price]

    if valid.size == 0:
        return np.nan
    return float(valid[np.argmin(np.abs(valid - price))])


def generate_signals(
    df_d1: pd.DataFrame,
    df_h4: pd.DataFrame,
    df_h1: pd.DataFrame,
    swing_lookback: int = 5,
    score_threshold: int = 5,
    session_start_utc: int = 3,
    session_end_utc: int = 11,
    apply_session_filter: bool = True,
    apply_volatility_filter: bool = True,
    apply_adx_filter: bool = True,
    min_adx: float = 20.0,
    adx_period: int = 14,
    require_d1_slope: bool = True,
    d1_slope_bars: int = 3,
    require_h4_alignment: bool = True,
    require_trend_alignment: bool = True,
    breakout_window: int = 5,
    sr_atr_mult: float = 0.75,
    sr_cluster_atr_mult: float = 0.5,
    retest_atr_mult: float = 0.5,
    fib_atr_mult: float = 0.5,
    sr_cluster_pct: float | None = None,
    sr_proximity_pct: float | None = None,
    retest_proximity_pct: float | None = None,
    fib_proximity_pct: float | None = None,
) -> pd.DataFrame:
    """
    Generate causal long/short trade signals from H1 data using multi-timeframe
    confluence (D1 bias & slope, H4 EMA21 trend, H1 EMA21 trend, ADX regime,
    directional candle strength, structure shifts, ATR-normalized retests,
    50% Fibonacci, and causal H4 S/R levels).
    """
    df = _prepare_ohlc(df_h1)
    if df.empty:
        return pd.DataFrame(columns=SIGNAL_COLUMNS)

    # 1. Compute all H1 indicators on the unbroken time series BEFORE masking/filtering.
    prev_close = df['close'].shift(1)
    tr = pd.concat(
        [
            df['high'] - df['low'],
            (df['high'] - prev_close).abs(),
            (df['low'] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df['atr'] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    df['adx'] = compute_adx(df['high'], df['low'], df['atr'], period=adx_period)
    vol_ok = (df['atr'] > df['atr'].rolling(50).mean()).fillna(False)
    adx_ok = (df['adx'] >= min_adx).fillna(False)

    df['ema21'] = df['close'].ewm(span=21, adjust=False).mean()
    df['trend_up'] = df['close'] > df['ema21']
    df['trend_down'] = df['close'] < df['ema21']

    # 2. Causal D1 & H4 higher-timeframe trend alignment.
    df['bias_up'], df['bias_down'] = _align_d1_bias(
        df,
        df_d1,
        require_d1_slope=require_d1_slope,
        d1_slope_bars=d1_slope_bars,
    )
    h4_up, h4_down = _align_h4_trend(df, df_h4)
    if not require_h4_alignment:
        h4_up = pd.Series(True, index=df.index)
        h4_down = pd.Series(True, index=df.index)

    # 3. Directional candle strength.
    df['body'] = (df['close'] - df['open']).abs()
    df['range'] = (df['high'] - df['low']).replace(0, np.nan)
    is_strong_body = (df['body'] > 0.5 * df['range']).fillna(False)
    is_strong_bull = is_strong_body & (df['close'] > df['open'])
    is_strong_bear = is_strong_body & (df['close'] < df['open'])

    # 4. Causal H1 swing detection & structure shifts.
    swing_high_conf, swing_low_conf = _detect_confirmed_swings(
        df['high'], df['low'], swing_lookback
    )
    df['last_hh'] = swing_high_conf.ffill()
    df['last_ll'] = swing_low_conf.ffill()

    fresh_choch_long = (df['close'] > df['last_hh']) & (df['close'].shift(1) <= df['last_hh'].shift(1))
    fresh_choch_short = (df['close'] < df['last_ll']) & (df['close'].shift(1) >= df['last_ll'].shift(1))
    df['CHOCH_long'] = (
        fresh_choch_long.rolling(breakout_window, min_periods=1).max() > 0
    ) & (df['close'] > df['last_hh'])
    df['CHOCH_short'] = (
        fresh_choch_short.rolling(breakout_window, min_periods=1).max() > 0
    ) & (df['close'] < df['last_ll'])

    df['MSS_long'] = (
        (df['high'] > df['high'].shift(1))
        & (df['low'] > df['low'].shift(1))
        & (df['close'] > df['last_ll'])
    ).fillna(False)
    df['MSS_short'] = (
        (df['low'] < df['low'].shift(1))
        & (df['high'] < df['high'].shift(1))
        & (df['close'] < df['last_hh'])
    ).fillna(False)

    # 5. ATR-normalized retest of broken swing level (scales uniformly across FX, metals, indices, crypto).
    pos_atr = df['atr'].where(df['atr'] > 0, np.nan)
    if retest_proximity_pct is not None:
        ret_tol_long = df['low'].replace(0, np.nan) * retest_proximity_pct
        ret_tol_short = df['high'].replace(0, np.nan) * retest_proximity_pct
    else:
        ret_tol_long = pos_atr * retest_atr_mult
        ret_tol_short = pos_atr * retest_atr_mult

    df['retest_long'] = (
        (df['low'] - df['last_hh']).abs() <= ret_tol_long
    ).fillna(False) & (df['close'] > df['last_hh'])
    df['retest_short'] = (
        (df['high'] - df['last_ll']).abs() <= ret_tol_short
    ).fillna(False) & (df['close'] < df['last_ll'])

    # 6. Rolling 50% Fibonacci retracement (ATR-normalized proximity).
    fib_high = df['high'].rolling(20).max()
    fib_low = df['low'].rolling(20).min()
    fib_50 = fib_high - (fib_high - fib_low) * 0.5
    fib_tol = df['close'].replace(0, np.nan) * fib_proximity_pct if fib_proximity_pct is not None else pos_atr * fib_atr_mult
    df['near_fib'] = ((df['close'] - fib_50).abs() <= fib_tol).fillna(False)

    # 7. Causal H4 Support / Resistance proximity (ATR-normalized).
    df['near_sr'], sr_data = _compute_causal_h4_sr(
        df_h1=df,
        df_h4=df_h4,
        sr_swing_lookback=swing_lookback,
        sr_atr_mult=sr_atr_mult,
        sr_cluster_atr_mult=sr_cluster_atr_mult,
        sr_proximity_pct=sr_proximity_pct,
        sr_cluster_pct=sr_cluster_pct,
    )

    # 8. Confluence scoring (7 directional + context factors).
    trend_aligned_long = df['trend_up'] & df['bias_up'] & h4_up
    trend_aligned_short = df['trend_down'] & df['bias_down'] & h4_down

    df['score_long'] = (
        trend_aligned_long.astype(int)
        + is_strong_bull.astype(int)
        + df['CHOCH_long'].astype(int)
        + df['MSS_long'].astype(int)
        + df['retest_long'].astype(int)
        + df['near_fib'].astype(int)
        + df['near_sr'].astype(int)
    )
    df['score_short'] = (
        trend_aligned_short.astype(int)
        + is_strong_bear.astype(int)
        + df['CHOCH_short'].astype(int)
        + df['MSS_short'].astype(int)
        + df['retest_short'].astype(int)
        + df['near_fib'].astype(int)
        + df['near_sr'].astype(int)
    )

    # 9. Apply volatility, ADX regime, & session masks strictly at signal entry selection.
    entry_mask = pd.Series(True, index=df.index)
    if apply_volatility_filter:
        entry_mask &= vol_ok
    if apply_adx_filter:
        entry_mask &= adx_ok
    if apply_session_filter:
        hour_utc = df['time'].dt.hour
        if session_start_utc <= session_end_utc:
            entry_mask &= (hour_utc >= session_start_utc) & (hour_utc <= session_end_utc)
        else:
            entry_mask &= (hour_utc >= session_start_utc) | (hour_utc <= session_end_utc)

    long_gate = trend_aligned_long if require_trend_alignment else pd.Series(True, index=df.index)
    short_gate = trend_aligned_short if require_trend_alignment else pd.Series(True, index=df.index)

    df['long_entry'] = entry_mask & long_gate & (df['score_long'] >= score_threshold)
    df['short_entry'] = entry_mask & short_gate & (df['score_short'] >= score_threshold)
    both = df['long_entry'] & df['short_entry']
    if both.any():
        df.loc[both & (df['score_long'] <= df['score_short']), 'long_entry'] = False
        df.loc[both & (df['score_short'] <= df['score_long']), 'short_entry'] = False

    signals = df[df['long_entry'] | df['short_entry']].copy()
    if signals.empty:
        return pd.DataFrame(columns=SIGNAL_COLUMNS)

    signals['direction'] = np.where(signals['long_entry'], 'long', 'short')
    signals['score'] = np.where(signals['long_entry'], signals['score_long'], signals['score_short'])

    sig_times = signals['time'].to_numpy(dtype='datetime64[ns]')
    sig_closes = signals['close'].to_numpy(dtype=float)
    sig_dirs = signals['direction'].to_numpy()
    signals['tp_level'] = [
        _causal_tp_level(ts, px, d, sr_data)
        for ts, px, d in zip(sig_times, sig_closes, sig_dirs)
    ]

    raw_stop = np.where(signals['direction'] == 'long', signals['last_ll'], signals['last_hh'])
    valid_stop = np.where(
        signals['direction'] == 'long',
        raw_stop < signals['close'],
        raw_stop > signals['close'],
    )
    signals['stop_level'] = np.where(valid_stop, raw_stop, np.nan)

    risk = (signals['close'] - signals['stop_level']).abs()
    reward = (signals['tp_level'] - signals['close']).abs()
    with np.errstate(divide='ignore', invalid='ignore'):
        signals['risk_reward'] = np.where((risk > 0) & np.isfinite(reward), reward / risk, np.nan)

    return signals[SIGNAL_COLUMNS].reset_index(drop=True)
