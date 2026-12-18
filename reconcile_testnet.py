import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
import requests

DEFAULT_TESTNET_BASE = "https://testnet.binance.vision"
MAINNET_HOSTS = ("api.binance.com", "fapi.binance.com", "dapi.binance.com")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def assert_testnet_only(base_url: str) -> str:
    url = base_url.rstrip("/")
    lower = url.lower()
    if any(host in lower for host in MAINNET_HOSTS):
        raise RuntimeError(f"BLOQUEADO: endpoint de mainnet detectado em reconciliacao Testnet: {url}")
    if "testnet" not in lower and "vision" not in lower:
        raise RuntimeError(f"BLOQUEADO: base_url nao parece ser Binance Testnet: {url}")
    return url


def sign_query_local(params: dict, secret: str) -> str:
    query = urlencode(params)
    sig = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={sig}"


def fetch_signed_via_signer(signer_url: str, api_key_bot: str, endpoint: str, params: dict, timeout: float):
    if not api_key_bot:
        raise RuntimeError("BOT_API_KEY obrigatoria ao usar SIGNER_URL (/sign).")
    payload = {"endpoint": endpoint, "params": params}
    headers = {
        "Content-Type": "application/json",
        "X-API-Key": api_key_bot,
    }
    resp = requests.post(f"{signer_url.rstrip('/')}/sign", json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data.get("query_string"), str) and "signature=" in data["query_string"]:
        return data["query_string"]
    sig = data.get("signature")
    if isinstance(sig, str) and len(sig) == 64:
        q = urlencode(sorted(params.items()))
        return f"{q}&signature={sig}"
    raise RuntimeError("Resposta invalida do api_signer.py em /sign.")


def get_server_time_offset_ms(base_url: str, timeout: float) -> int:
    local_before = int(time.time() * 1000)
    r = requests.get(f"{base_url}/api/v3/time", timeout=timeout)
    r.raise_for_status()
    server_ms = int(r.json()["serverTime"])
    local_after = int(time.time() * 1000)
    local_mid = (local_before + local_after) // 2
    return server_ms - local_mid


def signed_get(
    base_url: str,
    path: str,
    api_key: str,
    api_secret: str,
    extra_params: dict,
    offset_ms: int,
    recv_window: int,
    timeout: float,
    signer_url: str = "",
    bot_api_key: str = "",
):
    params = dict(extra_params)
    params["timestamp"] = int(time.time() * 1000) + offset_ms
    params["recvWindow"] = recv_window
    if signer_url:
        signed_qs = fetch_signed_via_signer(signer_url, bot_api_key, path, params, timeout)
    elif os.environ.get("ALLOW_LOCAL_HMAC_FALLBACK", "0") == "1":
        if not api_secret:
            raise RuntimeError("BINANCE_TESTNET_SECRET ausente para fallback HMAC local.")
        signed_qs = sign_query_local(params, api_secret)
    else:
        raise RuntimeError("SIGNER_URL nao configurado e fallback HMAC local desativado.")

    headers = {"X-MBX-APIKEY": api_key}
    r = requests.get(f"{base_url}{path}?{signed_qs}", headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()


def init_recon_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reconciliation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            symbol TEXT NOT NULL,
            status TEXT NOT NULL,
            drift_count INTEGER NOT NULL,
            clock_offset_ms INTEGER NOT NULL,
            db_usdt REAL NOT NULL,
            ex_usdt REAL NOT NULL,
            db_qty REAL NOT NULL,
            ex_qty REAL NOT NULL,
            open_orders_count INTEGER NOT NULL,
            ex_trades_count INTEGER NOT NULL,
            details_json TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def load_local_state(conn: sqlite3.Connection):
    row = conn.execute(
        "SELECT balance_usdt, position_qty, entry_price, realized_pnl_today, last_day FROM state WHERE id = 1"
    ).fetchone()
    if not row:
        return {"balance_usdt": 0.0, "position_qty": 0.0, "entry_price": 0.0, "realized_pnl_today": 0.0, "last_day": ""}
    return {
        "balance_usdt": float(row[0]),
        "position_qty": float(row[1]),
        "entry_price": float(row[2]),
        "realized_pnl_today": float(row[3]),
        "last_day": str(row[4]),
    }


def load_local_fills_count(conn: sqlite3.Connection, symbol: str) -> int:
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='fills'"
    ).fetchone()
    if not exists:
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM fills WHERE symbol = ?", (symbol,)).fetchone()[0])


def reconcile(
    db_path: str,
    symbol: str,
    base_url: str,
    api_key: str,
    api_secret: str,
    signer_url: str = "",
    bot_api_key: str = "",
    qty_tol: float = 1e-4,
    usdt_tol: float = 1.0,
    recv_window: int = 5000,
    timeout: float = 12.0,
    apply_state: bool = False,
):
    base_url = assert_testnet_only(base_url)
    offset_ms = get_server_time_offset_ms(base_url, timeout)

    account = signed_get(
        base_url, "/api/v3/account", api_key, api_secret, {}, offset_ms, recv_window, timeout, signer_url, bot_api_key
    )
    open_orders = signed_get(
        base_url,
        "/api/v3/openOrders",
        api_key,
        api_secret,
        {"symbol": symbol},
        offset_ms,
        recv_window,
        timeout,
        signer_url,
        bot_api_key,
    )
    my_trades = signed_get(
        base_url,
        "/api/v3/myTrades",
        api_key,
        api_secret,
        {"symbol": symbol, "limit": 50},
        offset_ms,
        recv_window,
        timeout,
        signer_url,
        bot_api_key,
    )

    balances = {b["asset"]: (float(b["free"]), float(b["locked"])) for b in account.get("balances", [])}
    ex_usdt_free, ex_usdt_locked = balances.get("USDT", (0.0, 0.0))
    ex_usdt = ex_usdt_free + ex_usdt_locked

    base_asset = symbol[:-4] if symbol.endswith("USDT") else symbol
    ex_qty_free, ex_qty_locked = balances.get(base_asset, (0.0, 0.0))
    ex_qty = ex_qty_free + ex_qty_locked

    conn = init_recon_db(db_path)
    local_state = load_local_state(conn)
    db_fills_count = load_local_fills_count(conn, symbol)

    drifts = []
    if abs(local_state["balance_usdt"] - ex_usdt) > usdt_tol:
        drifts.append(f"USDT drift: db={local_state['balance_usdt']:.4f} vs ex={ex_usdt:.4f}")
    if abs(local_state["position_qty"] - ex_qty) > qty_tol:
        drifts.append(f"{base_asset} qty drift: db={local_state['position_qty']:.6f} vs ex={ex_qty:.6f}")
    if len(open_orders) > 0:
        drifts.append(f"open_orders={len(open_orders)} (exigem revisao antes de novo sinal)")
    if len(my_trades) != db_fills_count:
        drifts.append(f"fills count mismatch: db={db_fills_count} vs ex_myTrades={len(my_trades)}")
    if abs(offset_ms) > 2000:
        drifts.append(f"clock_offset_ms={offset_ms} (>2000ms)")

    if apply_state and not open_orders:
        today = datetime.now(timezone.utc).date().isoformat()
        conn.execute(
            """
            INSERT INTO state (id, balance_usdt, position_qty, entry_price, realized_pnl_today, last_day)
            VALUES (1, ?, ?, 0.0, 0.0, ?)
            ON CONFLICT(id) DO UPDATE SET
                balance_usdt=excluded.balance_usdt,
                position_qty=excluded.position_qty,
                last_day=excluded.last_day
            """,
            (ex_usdt, ex_qty, today),
        )
        conn.commit()

    status = "OK" if not drifts else "DRIFT"
    details = {
        "drifts": drifts,
        "open_order_ids": [o.get("orderId") for o in open_orders],
        "ex_usdt_free": ex_usdt_free,
        "ex_usdt_locked": ex_usdt_locked,
        "ex_qty_free": ex_qty_free,
        "ex_qty_locked": ex_qty_locked,
        "applied_state": bool(apply_state and not open_orders),
    }

    conn.execute(
        """
        INSERT INTO reconciliation_runs (
            created_at, symbol, status, drift_count, clock_offset_ms,
            db_usdt, ex_usdt, db_qty, ex_qty, open_orders_count, ex_trades_count, details_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            utc_now_iso(),
            symbol,
            status,
            len(drifts),
            offset_ms,
            local_state["balance_usdt"],
            ex_usdt,
            local_state["position_qty"],
            ex_qty,
            len(open_orders),
            len(my_trades),
            json.dumps(details, ensure_ascii=True),
        ),
    )
    conn.commit()
    conn.close()

    print(f"[RECON {status}] {symbol} | drifts={len(drifts)} | clock_offset={offset_ms}ms | open_orders={len(open_orders)} | myTrades={len(my_trades)}")
    print(f"  USDT: db={local_state['balance_usdt']:.4f} | ex={ex_usdt:.4f} (free={ex_usdt_free:.4f}, locked={ex_usdt_locked:.4f})")
    print(f"  {base_asset}:  db={local_state['position_qty']:.6f} | ex={ex_qty:.6f} (free={ex_qty_free:.6f}, locked={ex_qty_locked:.6f})")
    for d in drifts:
        print(f"  - {d}")

    return 0 if status == "OK" else 2


def main():
    dry_run = os.environ.get("DRY_RUN", "1")
    if dry_run == "1" and os.environ.get("ALLOW_RECON_IN_DRY_RUN", "0") != "1":
        print("[SKIP] DRY_RUN=1 ativo. Defina ALLOW_RECON_IN_DRY_RUN=1 para testar leitura na Testnet.")
        sys.exit(0)

    db_path = os.environ.get("RECON_DB_PATH", os.environ.get("DB_PATH", "testnet.db"))
    symbol = os.environ.get("BOT_SYMBOL", "SOLUSDT").upper()
    base_url = os.environ.get("BINANCE_TESTNET_BASE_URL", DEFAULT_TESTNET_BASE)
    api_key = os.environ.get("BINANCE_TESTNET_API_KEY", "").strip()
    api_secret = os.environ.get("BINANCE_TESTNET_API_SECRET", "").strip()
    signer_url = os.environ.get("SIGNER_URL", "").strip()
    bot_api_key = os.environ.get("BOT_API_KEY", "").strip()
    apply_state = os.environ.get("RECON_APPLY_STATE", "0") == "1"

    if not api_key:
        print("[ERRO] BINANCE_TESTNET_API_KEY nao configurada.", file=sys.stderr)
        sys.exit(1)

    try:
        code = reconcile(
            db_path=db_path,
            symbol=symbol,
            base_url=base_url,
            api_key=api_key,
            api_secret=api_secret,
            signer_url=signer_url,
            bot_api_key=bot_api_key,
            apply_state=apply_state,
        )
        sys.exit(code)
    except Exception as e:
        print(f"[FALHA RECON] {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
