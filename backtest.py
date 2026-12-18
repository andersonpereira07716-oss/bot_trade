import math
import sqlite3
import requests
from datetime import datetime, timezone

SYMBOL = "BTCUSDT"
INTERVAL = "15m"
LIMIT = 500
FAST = 9
SLOW = 21
INITIAL_BALANCE = 1000.0
TRADE_SIZE = 100.0
FEE_RATE = 0.001        # 0.1% por lado (taker típico)
SLIPPAGE_RATE = 0.0005  # 0.05% de derrapagem simulada
SL_PCT = 0.01           # 1.0%
TP_PCT = 0.02           # 2.0%

def fetch_klines(symbol: str, interval: str, limit: int):
    url = "https://api.binance.com/api/v3/klines"
    r = requests.get(url, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=15)
    r.raise_for_status()
    rows = []
    for c in r.json():
        rows.append((
            int(c[0]),
            float(c[1]),
            float(c[2]),
            float(c[3]),
            float(c[4]),
            float(c[5]),
        ))
    return rows

def sma(values, period):
    return sum(values[-period:]) / period

def run_backtest():
    klines = fetch_klines(SYMBOL, INTERVAL, LIMIT)
    closes = [k[4] for k in klines]

    balance = INITIAL_BALANCE
    pos_qty = 0.0
    entry_price = 0.0
    trades = []
    equity_curve = []

    for i in range(SLOW, len(closes)):
        window = closes[: i + 1]
        price = closes[i]
        fast_prev = sma(window[:-2], FAST) if i >= SLOW + 1 else sma(window[:-1], FAST)
        slow_prev = sma(window[:-2], SLOW) if i >= SLOW + 1 else sma(window[:-1], SLOW)
        fast_now = sma(window[:-1], FAST)
        slow_now = sma(window[:-1], SLOW)

        crossed_up = fast_prev <= slow_prev and fast_now > slow_now
        crossed_down = fast_prev >= slow_prev and fast_now < slow_now

        if pos_qty > 0:
            chg = (price - entry_price) / entry_price
            reason = None
            if chg <= -SL_PCT:
                reason = "SL"
            elif chg >= TP_PCT:
                reason = "TP"
            elif crossed_down:
                reason = "CROSS_DOWN"

            if reason:
                exit_price = price * (1.0 - SLIPPAGE_RATE)
                gross = pos_qty * exit_price
                fee = gross * FEE_RATE
                net_proceeds = gross - fee
                pnl = net_proceeds - (pos_qty * entry_price)
                balance += net_proceeds
                trades.append((klines[i][0], "SELL", reason, exit_price, pnl))
                pos_qty = 0.0
                entry_price = 0.0

        elif crossed_up and balance >= TRADE_SIZE:
            entry_price = price * (1.0 + SLIPPAGE_RATE)
            fee = TRADE_SIZE * FEE_RATE
            net_size = TRADE_SIZE - fee
            pos_qty = net_size / entry_price
            balance -= TRADE_SIZE
            trades.append((klines[i][0], "BUY", "CROSS_UP", entry_price, -fee))

        equity = balance + (pos_qty * price)
        equity_curve.append(equity)

    if pos_qty > 0:
        last_price = closes[-1] * (1.0 - SLIPPAGE_RATE)
        gross = pos_qty * last_price
        fee = gross * FEE_RATE
        balance += gross - fee
        pos_qty = 0.0

    peak = INITIAL_BALANCE
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    closed_sells = [t for t in trades if t[1] == "SELL"]
    wins = sum(1 for t in closed_sells if t[4] > 0)
    win_rate = (wins / len(closed_sells) * 100.0) if closed_sells else 0.0
    net_pnl = balance - INITIAL_BALANCE
    ret_pct = (net_pnl / INITIAL_BALANCE) * 100.0

    print(f"=== BACKTEST {SYMBOL} {INTERVAL} ({len(klines)} candles) ===")
    print(f"Saldo Final: {balance:.2f} USDT | PnL Líquido: {net_pnl:+.2f} ({ret_pct:+.2f}%)")
    print(f"Trades Fechados: {len(closed_sells)} | Win Rate: {win_rate:.1f}% | Max Drawdown: {max_dd*100:.2f}%")

    with sqlite3.connect("bot_trade.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS backtest_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                final_balance REAL NOT NULL,
                net_pnl REAL NOT NULL,
                max_dd_pct REAL NOT NULL,
                closed_trades INTEGER NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO backtest_runs (created_at, symbol, interval, final_balance, net_pnl, max_dd_pct, closed_trades) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                SYMBOL,
                INTERVAL,
                balance,
                net_pnl,
                max_dd * 100.0,
                len(closed_sells),
            ),
        )

if __name__ == "__main__":
    run_backtest()
