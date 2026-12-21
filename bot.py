import os
import sqlite3
import time
import requests
from datetime import datetime, timezone
from notify import send_telegram

SYMBOL = os.environ.get("BOT_SYMBOL", "SOLUSDT").upper()
INTERVAL = os.environ.get("BOT_INTERVAL", "1d")
STRATEGY_MODE = os.environ.get("BOT_STRATEGY", "ma_cross").lower()
FAST_PERIOD = 9
SLOW_PERIOD = 21
MAX_DAILY_LOSS = 50.0
TRADE_SIZE_USDT = 100.0
FEE_RATE = 0.001
STOP_LOSS_PCT = 0.02
MAX_ATR_PCT = float(os.environ.get("BOT_MAX_ATR_PCT", "0.10"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
HEARTBEAT_EVERY = int(os.environ.get("HEARTBEAT_EVERY", "4"))  # ~2 min com poll de 30s
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "12"))
DB_PATH = "bot_trade.db"

def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            balance_usdt REAL NOT NULL,
            position_qty REAL NOT NULL,
            entry_price REAL NOT NULL,
            realized_pnl_today REAL NOT NULL,
            last_day TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty REAL NOT NULL,
            price REAL NOT NULL,
            pnl REAL NOT NULL
        )
    """)
    if not conn.execute("SELECT id FROM state WHERE id = 1").fetchone():
        today = datetime.now(timezone.utc).date().isoformat()
        conn.execute(
            "INSERT INTO state (id, balance_usdt, position_qty, entry_price, realized_pnl_today, last_day) VALUES (1, 1000.0, 0.0, 0.0, 0.0, ?)",
            (today,),
        )
    conn.commit()
    return conn

def atr_pct(klines, n=14):
    if len(klines) < n + 1:
        return 0.0
    trs = [
        max(
            klines[i][1] - klines[i][2],
            abs(klines[i][1] - klines[i - 1][3]),
            abs(klines[i][2] - klines[i - 1][3]),
        )
        for i in range(1, len(klines))
    ]
    last_c = klines[-1][3]
    return (sum(trs[-n:]) / n) / last_c if last_c > 0 else 0.0

def get_klines(symbol, interval, limit=80):
    r = requests.get(
        "https://api.binance.com/api/v3/klines",
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=HTTP_TIMEOUT,
    )
    r.raise_for_status()
    return [(float(c[1]), float(c[2]), float(c[3]), float(c[4])) for c in r.json()]

def sma(values, period):
    return sum(values[-period:]) / period

def main():
    conn = init_db()
    api_errors = 0
    tick_count = 0
    print(f"=== BOT SQLITE WAL | {SYMBOL} {INTERVAL} | modo={STRATEGY_MODE} | poll={POLL_SECONDS}s ===")

    while True:
        try:
            tick_count += 1
            balance_usdt, pos_qty, entry_price, pnl_today, last_day = conn.execute(
                "SELECT balance_usdt, position_qty, entry_price, realized_pnl_today, last_day FROM state WHERE id = 1"
            ).fetchone()

            today = datetime.now(timezone.utc).date().isoformat()
            if today != last_day:
                pnl_today = 0.0
                last_day = today

            if pnl_today <= -abs(MAX_DAILY_LOSS):
                conn.execute("UPDATE state SET realized_pnl_today=?, last_day=? WHERE id=1", (pnl_today, last_day))
                conn.commit()
                msg = f"[TRAVA] Perda diária atingida ({pnl_today:+.2f} USDT)."
                print(msg)
                send_telegram(msg)
                time.sleep(60)
                continue

            klines = get_klines(SYMBOL, INTERVAL, limit=80)
            closes = [k[3] for k in klines]
            highs = [k[1] for k in klines]
            price = closes[-1]
            vol = atr_pct(klines[:-1])
            vol_ok = 0.001 <= vol <= MAX_ATR_PCT

            if STRATEGY_MODE == "donchian":
                buy_sig = price > max(highs[-21:-1]) and vol_ok
                sell_sig = price < min(closes[-11:-1])
            else:
                fp, sp = sma(closes[:-2], FAST_PERIOD), sma(closes[:-2], SLOW_PERIOD)
                fn, sn = sma(closes[:-1], FAST_PERIOD), sma(closes[:-1], SLOW_PERIOD)
                buy_sig = (fp <= sp and fn > sn) and vol_ok
                sell_sig = fn < sn

            stop_hit = pos_qty > 0 and ((price - entry_price) / entry_price <= -STOP_LOSS_PCT)
            ts = datetime.now(timezone.utc).isoformat()

            if buy_sig and pos_qty == 0 and balance_usdt >= TRADE_SIZE_USDT:
                fee = TRADE_SIZE_USDT * FEE_RATE
                qty = (TRADE_SIZE_USDT - fee) / price
                balance_usdt -= TRADE_SIZE_USDT
                entry_price = price
                pos_qty = qty
                conn.execute(
                    "INSERT INTO fills (ts, symbol, side, qty, price, pnl) VALUES (?, ?, 'BUY', ?, ?, ?)",
                    (ts, SYMBOL, qty, price, -fee),
                )
                print(f"[COMPRA] {qty:.6f} @ {price:.4f} (fee {fee:.2f})")
                send_telegram(f"COMPRA {SYMBOL} {qty:.6f} @ {price:.4f}")
            elif pos_qty > 0 and (stop_hit or sell_sig):
                gross = pos_qty * price
                fee = gross * FEE_RATE
                net = gross - fee
                pnl = net - (pos_qty * entry_price)
                balance_usdt += net
                pnl_today += pnl
                conn.execute(
                    "INSERT INTO fills (ts, symbol, side, qty, price, pnl) VALUES (?, ?, 'SELL', ?, ?, ?)",
                    (ts, SYMBOL, pos_qty, price, pnl),
                )
                motivo = "SL" if stop_hit else "EXIT"
                print(f"[VENDA:{motivo}] {pos_qty:.6f} @ {price:.4f} | PnL: {pnl:+.2f}")
                send_telegram(f"VENDA {SYMBOL} ({motivo}) PnL {pnl:+.2f} USDT")
                pos_qty = 0.0
                entry_price = 0.0

            conn.execute(
                "UPDATE state SET balance_usdt=?, position_qty=?, entry_price=?, realized_pnl_today=?, last_day=? WHERE id=1",
                (balance_usdt, pos_qty, entry_price, pnl_today, last_day),
            )
            conn.commit()
            api_errors = 0

            if tick_count == 1 or tick_count % max(1, HEARTBEAT_EVERY) == 0:
                now_utc = datetime.now(timezone.utc).strftime("%H:%M:%S")
                print(
                    f"[HEARTBEAT {now_utc}Z] tick={tick_count} {SYMBOL} {INTERVAL} "
                    f"px={price:.4f} atr={vol*100:.2f}% vol_ok={int(vol_ok)} "
                    f"bal={balance_usdt:.2f} pos={pos_qty:.6f} pnl_dia={pnl_today:+.2f}"
                )
        except Exception as e:
            api_errors += 1
            now_utc = datetime.now(timezone.utc).strftime("%H:%M:%S")
            backoff = min(60, 2 ** min(api_errors, 5))
            print(f"[ERRO {api_errors} {now_utc}Z] {type(e).__name__}: {e} | backoff={backoff}s")
            if api_errors >= 5:
                send_telegram(f"ALERTA {SYMBOL}: {api_errors} erros consecutivos de API.")
                time.sleep(60)
                api_errors = 0
            else:
                time.sleep(backoff)
            continue
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
