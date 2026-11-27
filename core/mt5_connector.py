# core/mt5_connector.py

import os
from datetime import datetime, timezone
import MetaTrader5 as mt5
import pandas as pd

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


_TIMEFRAME_DELTAS = {
    "M5": pd.Timedelta(minutes=5),
    "M15": pd.Timedelta(minutes=15),
    "M30": pd.Timedelta(minutes=30),
    "H1": pd.Timedelta(hours=1),
    "H4": pd.Timedelta(hours=4),
    "D1": pd.Timedelta(days=1),
}


def connect_to_mt5():
    init_kwargs = {}
    mt5_path = os.getenv("MT5_PATH", "").strip().strip('"').strip("'")
    if mt5_path:
        if not os.path.exists(mt5_path):
            print(f"[ERROR] MT5_PATH does not exist: {mt5_path}")
            return False
        init_kwargs["path"] = mt5_path

    login = os.getenv("MT5_LOGIN", "").strip().strip('"').strip("'")
    password = os.getenv("MT5_PASSWORD", "").strip()
    server = os.getenv("MT5_SERVER", "").strip().strip('"').strip("'")

    has_any_auth = any([login, password, server])
    has_all_auth = all([login, password, server])
    if has_any_auth and not has_all_auth:
        print("[WARN] Partial MT5 credentials in .env; set all of MT5_LOGIN, MT5_PASSWORD, MT5_SERVER or remove all three to use the active MT5 login.")
    elif has_all_auth:
        try:
            init_kwargs["login"] = int(login)
        except ValueError:
            print(f"[ERROR] MT5_LOGIN must be a numeric account ID, got: {login!r}")
            return False
        init_kwargs["password"] = password
        init_kwargs["server"] = server

    if not mt5.initialize(**init_kwargs):
        err = mt5.last_error()
        print("[ERROR] MT5 initialization failed:", err)
        if isinstance(err, tuple) and len(err) > 0 and err[0] == -6:
            if has_all_auth:
                print(
                    f"[HINT] Authorization failed for login={login} server={server!r}. "
                    "Verify exact server name/MT5 trading password (wrap password in quotes in .env if it contains '#' or spaces), "
                    "or remove MT5_LOGIN/MT5_PASSWORD/MT5_SERVER from .env if MT5 is already logged in."
                )
            else:
                print(
                    "[HINT] The MT5 terminal is not authorized on an active account. "
                    "Log into your trading account inside MT5 (and verify MT5_PATH points to the running terminal64.exe)."
                )
        return False

    acct = mt5.account_info()
    if acct is not None:
        print(f"[OK] Connected to MetaTrader 5 (login={acct.login}, server={acct.server})")
    else:
        print("[OK] Connected to MetaTrader 5")
    return True


def _ensure_symbol_visible(symbol):
    info = mt5.symbol_info(symbol)
    if info is None:
        return None
    if not info.visible:
        mt5.symbol_select(symbol, True)
    return info


def get_data(symbol, timeframe, bars=1000, stale_days=7, closed_only=True):
    tf_map = {
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
    }

    if timeframe not in tf_map:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")

    tf = tf_map[timeframe]
    info = _ensure_symbol_visible(symbol)
    if info is None:
        print(f"[WARN] Symbol {symbol} not found in MT5.")
        return pd.DataFrame()

    # Start at pos=1 by default so the currently forming candle cannot repaint signals.
    start_pos = 1 if closed_only else 0
    tick = mt5.symbol_info_tick(symbol)
    rates = mt5.copy_rates_from_pos(symbol, tf, start_pos, bars)

    if rates is None or len(rates) == 0:
        rates = mt5.copy_rates_from(symbol, tf, datetime.now(timezone.utc), bars + (1 if closed_only else 0))

    if rates is None or len(rates) == 0:
        print(f"[WARN] No data returned for {symbol} on {timeframe}")
        return pd.DataFrame()

    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s')

    # If cached history lags current tick by > stale_days, request bars directly up to tick time.
    if tick is not None and tick.time > 0:
        tick_dt = pd.to_datetime(tick.time, unit='s')
        if (tick_dt - df['time'].max()) > pd.Timedelta(days=stale_days):
            fresh_rates = mt5.copy_rates_from(symbol, tf, tick_dt.to_pydatetime(), bars + (1 if closed_only else 0))
            if fresh_rates is not None and len(fresh_rates) > 0:
                df_fresh = pd.DataFrame(fresh_rates)
                df_fresh['time'] = pd.to_datetime(df_fresh['time'], unit='s')
                if df_fresh['time'].max() > df['time'].max():
                    df = df_fresh

    if closed_only and not df.empty:
        ref_now = pd.to_datetime(tick.time, unit='s') if (tick is not None and tick.time > 0) else pd.Timestamp.utcnow().tz_localize(None)
        bar_dur = _TIMEFRAME_DELTAS[timeframe]
        df = df[df['time'] + bar_dur <= ref_now].reset_index(drop=True)

    return df


def get_subbar_range(symbol, timeframe, start_time, end_time):
    """Fetch lower-timeframe bars (e.g. M5/M15) between start_time and end_time for intra-bar tie-breaking."""
    tf_map = {
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
    }
    if timeframe not in tf_map:
        raise ValueError(f"Unsupported sub-bar timeframe: {timeframe!r}")
    if _ensure_symbol_visible(symbol) is None:
        return pd.DataFrame()

    start_dt = pd.to_datetime(start_time).to_pydatetime()
    end_dt = pd.to_datetime(end_time).to_pydatetime()
    rates = mt5.copy_rates_range(symbol, tf_map[timeframe], start_dt, end_dt)
    if rates is None or len(rates) == 0:
        return pd.DataFrame()
    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s')
    return df
