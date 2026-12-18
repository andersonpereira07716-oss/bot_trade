import sqlite3
import requests
from datetime import datetime, timezone

CANDIDATES = [
    ("SOLUSDT", "1d", "ma_cross"),
    ("SOLUSDT", "1d", "donchian"),
    ("BNBUSDT", "1d", "ma_cross"),
    ("ETHUSDT", "1d", "ma_cross"),
    ("BTCUSDT", "1d", "donchian"),
    ("ETHUSDT", "1h", "ma_cross"),
]
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.0005
MAX_ATR_PCT = 0.10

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

def sim_slice(klines, mode, capital=1000.0, size=100.0):
    closes = [k[3] for k in klines]
    highs = [k[1] for k in klines]
    if len(closes) < 30:
        return 0.0, 0.0, 0
    bal, qty, entry = capital, 0.0, 0.0
    peak, max_dd, trades = capital, 0.0, 0

    for i in range(25, len(closes)):
        p = closes[i]
        if qty > 0:
            stop_hit = (p - entry) / entry <= -0.02
            exit_hit = (p < min(closes[i - 10 : i])) if mode == "donchian" else (sma(closes[:i], 9) < sma(closes[:i], 21))
            if stop_hit or exit_hit:
                exit_p = p * (1.0 - SLIPPAGE_RATE)
                bal += qty * exit_p * (1.0 - FEE_RATE)
                qty, entry = 0.0, 0.0
                trades += 1
        elif bal >= size:
            vol = atr_pct(klines[:i])
            if mode == "donchian":
                sig = p > max(highs[i - 20 : i]) and (0.001 <= vol <= MAX_ATR_PCT)
            else:
                fp, sp = sma(closes[:i - 1], 9), sma(closes[:i - 1], 21)
                fn, sn = sma(closes[:i], 9), sma(closes[:i], 21)
                sig = bool(fp and sp and fn and sn and fp <= sp and fn > sn and vol <= MAX_ATR_PCT)
            if sig:
                entry = p * (1.0 + SLIPPAGE_RATE)
                qty = (size * (1.0 - FEE_RATE)) / entry
                bal -= size
        eq = bal + qty * p
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak else 0.0)

    if qty > 0:
        bal += qty * closes[-1] * (1.0 - FEE_RATE) * (1.0 - SLIPPAGE_RATE)
        trades += 1

    return (bal - capital) / capital * 100.0, max_dd * 100.0, trades

def main():
    folds = [(120, 300, 300, 420), (200, 380, 380, 500), (280, 460, 460, 600)]
    rows = []
    for sym, iv, mode in CANDIDATES:
        kl = fetch_klines(sym, iv, 600)
        rets, dds, total_trades = [], [], 0
        for idx, (_, _, te_s, te_e) in enumerate(folds, 1):
            ret, dd, tr = sim_slice(kl[te_s:te_e], mode)
            rets.append(ret)
            dds.append(dd)
            total_trades += tr
            rows.append((
                datetime.now(timezone.utc).isoformat(),
                f"{sym}:{mode}",
                iv,
                idx,
                9 if mode == "ma_cross" else 20,
                21 if mode == "ma_cross" else 10,
                ret,
                dd,
                1,
            ))
        print(f"{sym:8s} {iv:3s} {mode:8s} | OOS médio {sum(rets)/len(rets):+6.2f}% | MaxDD {max(dds):5.2f}% | Trades {total_trades}")

    with sqlite3.connect("bot_trade.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS walk_forward_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                fold INTEGER NOT NULL,
                fast INTEGER NOT NULL,
                slow INTEGER NOT NULL,
                oos_ret_pct REAL NOT NULL,
                oos_dd_pct REAL NOT NULL,
                regime_filtered INTEGER NOT NULL DEFAULT 0
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(walk_forward_runs)").fetchall()}
        if "interval" not in cols:
            conn.execute("ALTER TABLE walk_forward_runs ADD COLUMN interval TEXT NOT NULL DEFAULT '1d'")
            conn.executemany(
                "INSERT INTO walk_forward_runs (created_at, symbol, interval, fold, fast, slow, oos_ret_pct, oos_dd_pct, regime_filtered) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        else:
            conn.executemany(
                "INSERT INTO walk_forward_runs (created_at, symbol, fold, fast, slow, oos_ret_pct, oos_dd_pct, regime_filtered) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(r[0], f"{r[1]}@{r[2]}", r[3], r[4], r[5], r[6], r[7], r[8]) for r in rows],
            )

if __name__ == "__main__":
    main()
