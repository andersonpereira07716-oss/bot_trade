import sqlite3
import requests
from datetime import datetime, timezone

SYMBOL = "BTCUSDT"
INTERVAL = "15m"
LIMIT = 1000
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.0005
ATR_PERIOD = 14
MIN_ATR_PCT = 0.0015   # 0.15% mínimo de volatilidade
MAX_ATR_PCT = 0.0250   # 2.50% teto contra exaustão

def fetch_klines(symbol, interval, limit):
    r = requests.get(
        "https://api.binance.com/api/v3/klines",
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    return [
        (float(c[1]), float(c[2]), float(c[3]), float(c[4]))
        for c in r.json()
    ]

def sma(arr, period):
    if len(arr) < period:
        return None
    return sum(arr[-period:]) / period

def atr_pct(klines_slice, period=ATR_PERIOD):
    if len(klines_slice) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(klines_slice)):
        _, h, l, _ = klines_slice[i]
        prev_c = klines_slice[i - 1][3]
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    recent_tr = sum(trs[-period:]) / period
    last_c = klines_slice[-1][3]
    return (recent_tr / last_c) if last_c > 0 else 0.0

def regime_ok(klines_slice, slow):
    closes = [k[3] for k in klines_slice]
    slow_now = sma(closes, slow)
    slow_prev = sma(closes[:-3], slow) if len(closes) >= slow + 4 else None
    if slow_now is None or slow_prev is None or slow_prev == 0:
        return False
    slope = (slow_now - slow_prev) / slow_prev
    vol = atr_pct(klines_slice)
    return (slope > 0.0005) and (MIN_ATR_PCT <= vol <= MAX_ATR_PCT)

def sim_window(klines, fast, slow, use_regime=True, capital=1000.0, size=100.0):
    bal = capital
    qty = 0.0
    entry = 0.0
    eq_curve = []
    closes = [k[3] for k in klines]

    for i in range(slow + 4, len(klines)):
        p = closes[i]
        fp, sp = sma(closes[:i-1], fast), sma(closes[:i-1], slow)
        fn, sn = sma(closes[:i], fast), sma(closes[:i], slow)
        if None in (fp, sp, fn, sn):
            continue

        if qty > 0 and ((p - entry) / entry <= -0.01 or (fp >= sp and fn < sn)):
            exit_p = p * (1.0 - SLIPPAGE_RATE)
            gross = qty * exit_p
            bal += gross * (1.0 - FEE_RATE)
            qty = 0.0
        elif qty == 0 and fp <= sp and fn > sn and bal >= size:
            ok = regime_ok(klines[:i], slow) if use_regime else True
            if ok:
                entry = p * (1.0 + SLIPPAGE_RATE)
                qty = (size * (1.0 - FEE_RATE)) / entry
                bal -= size
        eq_curve.append(bal + qty * p)

    peak = capital
    max_dd = 0.0
    for eq in eq_curve:
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak else 0.0)
    ret = ((eq_curve[-1] - capital) / capital * 100.0) if eq_curve else 0.0
    return ret, max_dd * 100.0

def main():
    klines = fetch_klines(SYMBOL, INTERVAL, LIMIT)
    folds = [(0, 400, 400, 600), (200, 600, 600, 800), (400, 800, 800, 1000)]
    grid = [(5, 15), (9, 21), (12, 26), (20, 50)]
    oos_raw, oos_reg = [], []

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
        if "regime_filtered" not in cols:
            conn.execute("ALTER TABLE walk_forward_runs ADD COLUMN regime_filtered INTEGER NOT NULL DEFAULT 0")

        for idx, (tr_s, tr_e, te_s, te_e) in enumerate(folds, 1):
            best_raw = max(grid, key=lambda pair: sim_window(klines[tr_s:tr_e], pair[0], pair[1], use_regime=False)[0])
            ret_raw, dd_raw = sim_window(klines[te_s:te_e], best_raw[0], best_raw[1], use_regime=False)
            oos_raw.append(ret_raw)

            best_reg = max(grid, key=lambda pair: sim_window(klines[tr_s:tr_e], pair[0], pair[1], use_regime=True)[0])
            ret_reg, dd_reg = sim_window(klines[te_s:te_e], best_reg[0], best_reg[1], use_regime=True)
            oos_reg.append(ret_reg)

            print(
                f"Fold {idx}: RAW MA{best_raw[0]}/{best_raw[1]} {ret_raw:+.2f}% (DD {dd_raw:.2f}%) | "
                f"REGIME MA{best_reg[0]}/{best_reg[1]} {ret_reg:+.2f}% (DD {dd_reg:.2f}%)"
            )
            now_iso = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO walk_forward_runs (created_at, symbol, fold, fast, slow, oos_ret_pct, oos_dd_pct, regime_filtered) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now_iso, SYMBOL, idx, best_raw[0], best_raw[1], ret_raw, dd_raw, 0),
            )
            conn.execute(
                "INSERT INTO walk_forward_runs (created_at, symbol, fold, fast, slow, oos_ret_pct, oos_dd_pct, regime_filtered) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now_iso, SYMBOL, idx, best_reg[0], best_reg[1], ret_reg, dd_reg, 1),
            )

    print(f"Média OOS RAW: {sum(oos_raw)/len(oos_raw):+.2f}% | REGIME: {sum(oos_reg)/len(oos_reg):+.2f}%")

if __name__ == "__main__":
    main()
