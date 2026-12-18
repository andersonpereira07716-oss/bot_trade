from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping
import urllib.parse
import urllib.request

from signer_client import post_signer_json

TERMINAL_EXCHANGE_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
ACTIVE_EXCHANGE_STATUSES = {"NEW", "PARTIALLY_FILLED", "PENDING_CANCEL"}


@dataclass(frozen=True)
class ResolutionSummary:
    checked: int
    resolved_open: int
    resolved_terminal: int
    still_ambiguous: int
    errors: tuple[str, ...]


def ensure_order_intents_table(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_intents (
            client_order_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty TEXT NOT NULL,
            price TEXT,
            status TEXT NOT NULL,
            exchange_order_id TEXT,
            exchange_status TEXT,
            last_error TEXT,
            updated_at_ms INTEGER NOT NULL
        );
        """
    )
    conn.commit()


def _signed_get_binance(
    *,
    signer_url: str,
    signer_api_key: str,
    binance_base_url: str,
    binance_api_key: str,
    endpoint: str,
    params: Mapping[str, Any],
    timeout_s: float = 10.0,
) -> tuple[bool, Any, str | None]:
    sign_resp = post_signer_json(
        signer_url=signer_url,
        path="/sign",
        api_key=signer_api_key,
        body={"endpoint": endpoint, "params": dict(params)},
        timeout_s=5.0,
        max_retries=2,
    )
    if not sign_resp.ok or not isinstance(sign_resp.payload, dict):
        return False, None, f"sign_failed:{sign_resp.classification}:{sign_resp.status}"

    qs = str(sign_resp.payload.get("query_string") or "").lstrip("?")
    if not qs:
        return False, None, "sign_missing_query_string"

    url = f"{binance_base_url.rstrip('/')}{endpoint}?{qs}"
    req = urllib.request.Request(url, headers={"X-MBX-APIKEY": binance_api_key}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(raw), None
    except Exception as exc:
        return False, None, f"binance_get_error:{type(exc).__name__}:{exc}"


def _index_orders_by_client_id(orders: Iterable[Any]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in orders:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("clientOrderId") or "").strip()
        if cid:
            indexed[cid] = item
    return indexed


def resolve_ambiguous_orders(
    *,
    db_path: str,
    symbol: str,
    signer_url: str,
    signer_api_key: str,
    binance_base_url: str,
    binance_api_key: str,
    clock_offset_ms: int = 0,
    notify_fn: Callable[[str], None] | None = None,
) -> ResolutionSummary:
    sym = symbol.strip().upper()
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        ensure_order_intents_table(conn)
        rows = conn.execute(
            """
            SELECT client_order_id, status
            FROM order_intents
            WHERE symbol = ? AND status IN ('ambiguous', 'submitted')
            ORDER BY updated_at_ms ASC
            """,
            (sym,),
        ).fetchall()

        if not rows:
            return ResolutionSummary(0, 0, 0, 0, ())

        now_ms = int(time.time() * 1000) + int(clock_offset_ms)
        ok_open, open_payload, open_err = _signed_get_binance(
            signer_url=signer_url,
            signer_api_key=signer_api_key,
            binance_base_url=binance_base_url,
            binance_api_key=binance_api_key,
            endpoint="/api/v3/openOrders",
            params={"symbol": sym, "timestamp": now_ms},
        )

        errors: list[str] = []
        open_map: dict[str, dict[str, Any]] = {}
        if ok_open and isinstance(open_payload, list):
            open_map = _index_orders_by_client_id(open_payload)
        else:
            errors.append(open_err or "openOrders_invalid_payload")

        resolved_open = 0
        resolved_terminal = 0
        still_ambiguous = 0
        unresolved_cids: list[str] = []

        for cid, _prev_status in rows:
            if cid in open_map:
                order = open_map[cid]
                ex_status = str(order.get("status") or "NEW")
                ex_id = str(order.get("orderId") or "")
                conn.execute(
                    """
                    UPDATE order_intents
                    SET status = 'open',
                        exchange_order_id = ?,
                        exchange_status = ?,
                        last_error = NULL,
                        updated_at_ms = ?
                    WHERE client_order_id = ?
                    """,
                    (ex_id, ex_status, now_ms, cid),
                )
                resolved_open += 1
                continue

            # Nao esta em openOrders: consulta allOrders pelo origClientOrderId
            ok_all, all_payload, all_err = _signed_get_binance(
                signer_url=signer_url,
                signer_api_key=signer_api_key,
                binance_base_url=binance_base_url,
                binance_api_key=binance_api_key,
                endpoint="/api/v3/allOrders",
                params={
                    "symbol": sym,
                    "origClientOrderId": cid,
                    "timestamp": int(time.time() * 1000) + int(clock_offset_ms),
                },
            )
            matched: dict[str, Any] | None = None
            if ok_all and isinstance(all_payload, list):
                by_cid = _index_orders_by_client_id(all_payload)
                matched = by_cid.get(cid)
            else:
                errors.append(f"{cid}:{all_err or 'allOrders_invalid_payload'}")

            if matched is not None:
                ex_status = str(matched.get("status") or "")
                ex_id = str(matched.get("orderId") or "")
                new_status = "acked" if ex_status in TERMINAL_EXCHANGE_STATUSES or ex_status in ACTIVE_EXCHANGE_STATUSES else "ambiguous"
                conn.execute(
                    """
                    UPDATE order_intents
                    SET status = ?,
                        exchange_order_id = ?,
                        exchange_status = ?,
                        last_error = NULL,
                        updated_at_ms = ?
                    WHERE client_order_id = ?
                    """,
                    (new_status, ex_id, ex_status, now_ms, cid),
                )
                if new_status == "acked":
                    resolved_terminal += 1
                else:
                    still_ambiguous += 1
                    unresolved_cids.append(cid)
            else:
                err_msg = errors[-1] if errors else "not_found_in_open_or_all_orders"
                conn.execute(
                    """
                    UPDATE order_intents
                    SET status = 'ambiguous',
                        last_error = ?,
                        updated_at_ms = ?
                    WHERE client_order_id = ?
                    """,
                    (err_msg[:240], now_ms, cid),
                )
                still_ambiguous += 1
                unresolved_cids.append(cid)

        conn.commit()

        if still_ambiguous > 0 and notify_fn is not None:
            notify_fn(
                f"[BOT_TRADE] {still_ambiguous} ordem(ns) ambiguous em {sym}: {', '.join(unresolved_cids[:5])}"
            )

        return ResolutionSummary(
            checked=len(rows),
            resolved_open=resolved_open,
            resolved_terminal=resolved_terminal,
            still_ambiguous=still_ambiguous,
            errors=tuple(errors),
        )
    finally:
        conn.close()
