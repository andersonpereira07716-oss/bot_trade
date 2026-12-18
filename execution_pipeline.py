from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import sqlite3
import time
from typing import Any, Callable

from ambiguous_resolver import ensure_order_intents_table, resolve_ambiguous_orders
from order_filters import (
    SymbolFilters,
    build_client_order_id,
    format_decimal,
    validate_and_quantize_order,
)
from signer_client import post_signer_json


@dataclass(frozen=True)
class ExecutionOutcome:
    action: str  # blocked_pending | invalid_filter | dry_run_recorded | signed_submitted | rejected | ambiguous
    client_order_id: str | None
    detail: str
    qty: str | None = None
    notional: str | None = None


def _upsert_intent(
    conn: sqlite3.Connection,
    *,
    client_order_id: str,
    symbol: str,
    side: str,
    qty: str,
    price: str | None,
    status: str,
    last_error: str | None = None,
    exchange_status: str | None = None,
) -> None:
    now_ms = int(time.time() * 1000)
    conn.execute(
        """
        INSERT INTO order_intents (
            client_order_id, symbol, side, qty, price, status,
            exchange_order_id, exchange_status, last_error, updated_at_ms
        )
        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
        ON CONFLICT(client_order_id) DO UPDATE SET
            status = excluded.status,
            exchange_status = COALESCE(excluded.exchange_status, order_intents.exchange_status),
            last_error = excluded.last_error,
            updated_at_ms = excluded.updated_at_ms
        """,
        (client_order_id, symbol, side, qty, price, status, exchange_status, last_error, now_ms),
    )
    conn.commit()


def execute_bar_signal(
    *,
    db_path: str,
    filters: SymbolFilters,
    interval: str,
    strategy: str,
    side: str,
    raw_qty: Decimal | str,
    ref_price: Decimal | str,
    bar_open_ms: int,
    dry_run: bool,
    signer_url: str,
    signer_api_key: str,
    binance_base_url: str,
    binance_api_key: str,
    clock_offset_ms: int = 0,
    order_type: str = "MARKET",
    notify_fn: Callable[[str], None] | None = None,
) -> ExecutionOutcome:
    sym = filters.symbol.strip().upper()

    # 1) Gate de reconciliacao antes de qualquer intencao nova
    summary = resolve_ambiguous_orders(
        db_path=db_path,
        symbol=sym,
        signer_url=signer_url,
        signer_api_key=signer_api_key,
        binance_base_url=binance_base_url,
        binance_api_key=binance_api_key,
        clock_offset_ms=clock_offset_ms,
        notify_fn=notify_fn,
    )
    if summary.resolved_open > 0 or summary.still_ambiguous > 0:
        msg = f"open={summary.resolved_open}, ambiguous={summary.still_ambiguous}"
        if notify_fn:
            notify_fn(f"[BOT_TRADE] Execucao bloqueada em {sym}: {msg}")
        return ExecutionOutcome("blocked_pending", None, msg)

    # 2) Validacao e quantizacao estrita em Decimal
    validation = validate_and_quantize_order(
        filters,
        side=side,
        raw_qty=raw_qty,
        ref_price=ref_price,
        order_type=order_type,
    )
    if not validation.ok:
        return ExecutionOutcome("invalid_filter", None, validation.reason or "invalid_order")

    qty_str = format_decimal(validation.qty)
    price_str = format_decimal(validation.price) if validation.price is not None else None
    notional_str = format_decimal(validation.notional)
    client_id = build_client_order_id(
        symbol=sym,
        interval=interval,
        strategy=strategy,
        side=validation.side,
        bar_open_ms=bar_open_ms,
    )

    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        ensure_order_intents_table(conn)
        existing = conn.execute(
            "SELECT status FROM order_intents WHERE client_order_id = ?",
            (client_id,),
        ).fetchone()
        if existing and existing[0] in {"acked", "open", "dry_run"}:
            return ExecutionOutcome(
                "dry_run_recorded" if existing[0] == "dry_run" else "signed_submitted",
                client_id,
                f"idempotent_skip:{existing[0]}",
                qty_str,
                notional_str,
            )

        _upsert_intent(
            conn,
            client_order_id=client_id,
            symbol=sym,
            side=validation.side,
            qty=qty_str,
            price=price_str,
            status="intent",
        )

        if dry_run:
            _upsert_intent(
                conn,
                client_order_id=client_id,
                symbol=sym,
                side=validation.side,
                qty=qty_str,
                price=price_str,
                status="dry_run",
                exchange_status="DRY_RUN",
            )
            return ExecutionOutcome("dry_run_recorded", client_id, "DRY_RUN=1 (sem envio)", qty_str, notional_str)

        params: dict[str, Any] = {
            "symbol": sym,
            "side": validation.side,
            "type": order_type.strip().upper(),
            "quantity": qty_str,
            "newClientOrderId": client_id,
            "timestamp": int(time.time() * 1000) + int(clock_offset_ms),
        }
        if price_str is not None:
            params["price"] = price_str
            params["timeInForce"] = "GTC"

        _upsert_intent(
            conn,
            client_order_id=client_id,
            symbol=sym,
            side=validation.side,
            qty=qty_str,
            price=price_str,
            status="submitted",
        )

        resp = post_signer_json(
            signer_url=signer_url,
            path="/sign",
            api_key=signer_api_key,
            body={"endpoint": "/api/v3/order", "params": params},
        )
        payload_txt = json.dumps(resp.payload, separators=(",", ":"))[:240]

        if resp.ok:
            _upsert_intent(
                conn,
                client_order_id=client_id,
                symbol=sym,
                side=validation.side,
                qty=qty_str,
                price=price_str,
                status="signed",
                exchange_status="SIGNED_ONLY",
            )
            return ExecutionOutcome("signed_submitted", client_id, payload_txt, qty_str, notional_str)

        if resp.classification in {"client_error", "auth_error"}:
            _upsert_intent(
                conn,
                client_order_id=client_id,
                symbol=sym,
                side=validation.side,
                qty=qty_str,
                price=price_str,
                status="rejected",
                last_error=f"{resp.classification}:{resp.status}:{payload_txt}",
            )
            if notify_fn:
                notify_fn(f"[BOT_TRADE] Ordem rejeitada ({resp.status}) em {sym}: {client_id}")
            return ExecutionOutcome("rejected", client_id, payload_txt, qty_str, notional_str)

        _upsert_intent(
            conn,
            client_order_id=client_id,
            symbol=sym,
            side=validation.side,
            qty=qty_str,
            price=price_str,
            status="ambiguous",
            last_error=f"{resp.classification}:{resp.status}:{payload_txt}",
        )
        if notify_fn:
            notify_fn(f"[BOT_TRADE] Ordem ambiguous em {sym}: {client_id} ({resp.classification})")
        return ExecutionOutcome("ambiguous", client_id, payload_txt, qty_str, notional_str)
    finally:
        conn.close()
