import os
import time
from datetime import datetime, timezone

import MetaTrader5 as mt5
import pandas as pd
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from core.memory_tracker import MemoryTracker
from core.mt5_connector import connect_to_mt5, get_data
from core.signal_engine import generate_signals, get_session_params

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

CHECK_INTERVAL_MINUTES = 15
PRICE_UPDATE_INTERVAL_MINUTES = 15
MAX_SIGNAL_AGE_HOURS = 2
SCORE_THRESHOLD = 5
PRIMARY_STOP_ATR = 1.5
PRIMARY_RR_RATIO = 2.5
MIN_ADX = 20.0

SYMBOLS = ['XAUUSDm', 'EURUSDm', 'AUDUSDm', 'BTCUSDm']


def _active_symbols_for_time(symbols: list[str], now_utc: datetime) -> list[str]:
    """Return symbols whose markets are open (crypto trades 24/7; FX/metals pause on weekends)."""
    if now_utc.weekday() < 5:
        return list(symbols)
    return [s for s in symbols if s.upper().startswith(('BTC', 'ETH', 'SOL'))]


def send_telegram_message(message: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        'chat_id': TELEGRAM_CHAT_ID,
        'text': message,
    }
    try:
        response = requests.post(url, data=payload, timeout=10)
        if response.status_code == 200:
            print("✅ Telegram message sent.")
        else:
            print(f"❌ Telegram error: {response.text}")
    except Exception as e:
        print(f"❌ Telegram exception: {e}")


def _fmt_price(symbol: str, value: float) -> str:
    decimals = 5 if value < 10 else 2
    return f"{value:.{decimals}f}"


def send_live_prices(symbols):
    now_str = datetime.now(timezone.utc).strftime('%H:%M:%S')
    message = f"📡 Live Prices @ {now_str} UTC\n"
    for symbol in symbols:
        tick = mt5.symbol_info_tick(symbol)
        if tick:
            message += f"\n{symbol}\nBid: {_fmt_price(symbol, tick.bid)}\nAsk: {_fmt_price(symbol, tick.ask)}"
        else:
            message += f"\n{symbol} ❌ No tick data"
    send_telegram_message(message)


def run_live_engine():
    if not connect_to_mt5():
        raise RuntimeError("❌ Could not connect to MetaTrader 5.")

    tracker = MemoryTracker()
    last_price_alert_time = None
    send_telegram_message("🟢 Live Engine Started\nMonitoring top basket...")
    print("🚀 Live engine initialized.")

    while True:
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        if mt5.terminal_info() is None:
            print("⚠️ MT5 disconnected, attempting reconnect...")
            if not connect_to_mt5():
                time.sleep(60)
                continue

        active_symbols = _active_symbols_for_time(SYMBOLS, now)
        if not active_symbols:
            print("⏸ Market closed (weekend). Sleeping...")
            time.sleep(60 * 15)
            continue

        if (
            last_price_alert_time is None
            or (now - last_price_alert_time).total_seconds() >= PRICE_UPDATE_INTERVAL_MINUTES * 60
        ):
            send_live_prices(active_symbols)
            last_price_alert_time = now

        for symbol in active_symbols:
            print(f"\n🔍 Checking {symbol} @ {now.strftime('%Y-%m-%d %H:%M:%S')} UTC")

            d1 = get_data(symbol, "D1", 500, closed_only=True)
            h4 = get_data(symbol, "H4", 2000, closed_only=True)
            h1 = get_data(symbol, "H1", 2000, closed_only=True)

            if d1.empty or h4.empty or h1.empty:
                print(f"⚠️ Skipping {symbol}: Missing candle data.")
                continue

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
                print(f"📭 No signals for {symbol}")
                continue

            latest = signals.iloc[-1]
            signal_time = pd.to_datetime(latest['time']).to_pydatetime()
            if (now - signal_time).total_seconds() > MAX_SIGNAL_AGE_HOURS * 3600:
                print(f"⏳ Latest signal for {symbol} ({signal_time}) is older than {MAX_SIGNAL_AGE_HOURS}h; skipping.")
                continue

            direction = latest['direction']
            entry_price = float(latest['close'])
            atr_val = float(latest['atr'])
            tp_level = latest['tp_level']

            if tracker.already_traded(symbol, signal_time, direction):
                print(f"⏩ Already alerted for this signal: {symbol} | {signal_time}")
                continue

            mult = 1.0 if direction == 'long' else -1.0
            sl = entry_price - mult * atr_val * PRIMARY_STOP_ATR
            tp = entry_price + mult * atr_val * PRIMARY_STOP_ATR * PRIMARY_RR_RATIO
            tp_sr_text = _fmt_price(symbol, float(tp_level)) if not pd.isna(tp_level) else "Not defined"

            print(f"📡 Sending signal: {symbol} | {direction.upper()} @ {_fmt_price(symbol, entry_price)}")
            message = (
                f"📊 NEW SIGNAL ALERT\n"
                f"🕒 Time: {signal_time} UTC\n"
                f"💹 Symbol: {symbol}\n"
                f"📈 Direction: {direction.upper()}\n"
                f"💰 Entry: {_fmt_price(symbol, entry_price)}\n"
                f"🛑 ATR SL ({PRIMARY_STOP_ATR}x): {_fmt_price(symbol, sl)}\n"
                f"🎯 ATR TP ({PRIMARY_RR_RATIO}:1): {_fmt_price(symbol, tp)}\n"
                f"⚙️ Dynamic Rules: BE + Swing Trail @ +1.5R | Exit on H1 EMA21 / H4 flip\n"
                f"🧱 H4 S/R Target: {tp_sr_text}"
            )
            send_telegram_message(message)
            tracker.mark_traded(symbol, signal_time, direction)

        print(f"\n⏳ Sleeping for {CHECK_INTERVAL_MINUTES} minutes...\n")
        time.sleep(CHECK_INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    run_live_engine()
