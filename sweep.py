import sqlite3
import requests
from datetime import datetime, timezone

PAIRS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]
INTERVALS = ["15m", "1h", "4h", "1d"]
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.0005

def fetch_klines(symbol, interval, limit=600):
    r = requests.get(
        "https://api.binance.com/api/v3/klines",
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    return [(float(c[1]), float(c[2]), float(c[3]), float(c[4])) for c in r.json()]

def sma(arr, n):
    return sum(arr[-n:]) / n if len(arr) >= n else None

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

def eval_strategy(klines, mode="donchian", capital=1000.0, size=100.0):
    closes = [k[3] for k in klines]
    highs = [k[1] for k in klines]
    bal, qty, entry = capital, 0.0, 0.0
    wins, losses, gross_win, gross_loss = 0, 0, 0.0, 0.0
    peak, max_dd = capital, 0.0

    for i in range(25, len(closes)):
        p = closes[i]
        if qty > 0:
            stop_hit = (p - entry) / entry <= -0.02
            exit_hit = (p < min(closes[i - 10 : i])) if mode == "donchian" else (sma(closes[:i], 9) < sma(closes[:i], 21))
            if stop_hit or exit_hit:
                exit_p = p * (1.0 - SLIPPAGE_RATE)
                net = qty * exit_p * (1.0 - FEE_RATE)
                pnl = net - (qty * entry)
                bal += net
                if pnl >= 0:
                    wins += 1
                    gross_win += pnl
                else:
                    losses += 1
                    gross_loss += abs(pnl)
                qty, entry = 0.0, 0.0
        elif bal >= size:
            vol = atr_pct(klines[:i])
            if mode == "donchian":
                entry_sig = p > max(highs[i - 20 : i]) and (0.001 <= vol <= 0.06)
            else:
                fp, sp = sma(closes[:i - 1], 9), sma(closes[:i - 1], 21)
                fn, sn = sma(closes[:i], 9), sma(closes[:i], 21)
                entry_sig = bool(fp and sp and fn and sn and fp <= sp and fn > sn and vol <= 0.06)
            if entry_sig:
                entry = p * (1.0 + SLIPPAGE_RATE)
                qty = (size * (1.0 - FEE_RATE)) / entry
                bal -= size

        eq = bal + qty * p
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak else 0.0)

    if qty > 0:
        bal += qty * closes[-1] * (1.0 - FEE_RATE) * (1.0 - SLIPPAGE_RATE)

    ret_pct = (bal - capital) / capital * 100.0
    bh_pct = ((closes[-1] - closes[25]) / closes[25] * 100.0) if closes[25] else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    return ret_pct, bh_pct, max_dd * 100.0, pf, wins + losses

def main():
    rows = []
    for sym in PAIRS:
        for iv in INTERVALS:
            try:
                kl = fetch_klines(sym, iv, 600)
                split = int(len(kl) * 0.6)
                for mode in ("donchian", "ma_cross"):
                    ret, bh, dd, pf, trades = eval_strategy(kl[split:], mode=mode)
                    approved = (ret > 0.0) and (ret > bh) and (pf >= 1.2) and (dd <= 12.0) and (trades >= 2)
                    status = "APPROVED" if approved else "REJECTED"
                    print(
                        f"{sym:8s} {iv:3s} {mode:8s} | OOS {ret:+6.2f}% | B&H {bh:+6.2f}% | "
                        f"DD {dd:5.2f}% | PF {pf:5.2f} | T {trades:2d} | {status}"
                    )
                    rows.append((datetime.now(timezone.utc).isoformat(), f"{sym}:{mode}", iv, ret, dd, pf, trades, int(approved)))
            except Exception as e:
                print(f"{sym:8s} {iv:3s} | ERRO: {e}")

    with sqlite3.connect("bot_trade.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sweep_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                oos_ret_pct REAL NOT NULL,
                oos_dd_pct REAL NOT NULL,
                profit_factor REAL NOT NULL,
                trades INTEGER NOT NULL,
                approved INTEGER NOT NULL
            )
        """)
        conn.executemany(
            "INSERT INTO sweep_runs (created_at, symbol, interval, oos_ret_pct, oos_dd_pct, profit_factor, trades, approved) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

if __name__ == "__main__":
    main()
