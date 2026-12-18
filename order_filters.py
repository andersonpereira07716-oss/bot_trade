from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import hashlib
import re
from typing import Any, Mapping

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,36}$")


@dataclass(frozen=True)
class SymbolFilters:
    symbol: str
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal | None
    tick_size: Decimal
    min_price: Decimal
    max_price: Decimal | None
    min_notional: Decimal
    apply_min_to_market: bool = True

    @classmethod
    def from_exchange_info(cls, payload: Mapping[str, Any], symbol: str = "SOLUSDT") -> "SymbolFilters":
        sym = symbol.strip().upper()
        symbols = payload.get("symbols") or []
        entry = next((s for s in symbols if str(s.get("symbol", "")).upper() == sym), None)
        if not entry:
            raise ValueError(f"Simbolo {sym} nao encontrado em exchangeInfo")

        filters = {f.get("filterType"): f for f in (entry.get("filters") or []) if f.get("filterType")}

        lot = filters.get("LOT_SIZE") or {}
        price = filters.get("PRICE_FILTER") or {}
        notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}

        step_size = _to_decimal(lot.get("stepSize"), "LOT_SIZE.stepSize")
        min_qty = _to_decimal(lot.get("minQty"), "LOT_SIZE.minQty")
        max_qty_raw = lot.get("maxQty")
        max_qty = _to_decimal(max_qty_raw, "LOT_SIZE.maxQty") if max_qty_raw not in (None, "", "0") else None

        tick_size = _to_decimal(price.get("tickSize"), "PRICE_FILTER.tickSize")
        min_price = _to_decimal(price.get("minPrice"), "PRICE_FILTER.minPrice")
        max_price_raw = price.get("maxPrice")
        max_price = _to_decimal(max_price_raw, "PRICE_FILTER.maxPrice") if max_price_raw not in (None, "", "0") else None

        notional_raw = notional.get("minNotional")
        if notional_raw in (None, ""):
            raise ValueError(f"Filtro NOTIONAL/MIN_NOTIONAL ausente para {sym}")
        min_notional = _to_decimal(notional_raw, "NOTIONAL.minNotional")
        apply_market = bool(notional.get("applyMinToMarket", True))

        if step_size <= 0 or tick_size <= 0 or min_notional <= 0:
            raise ValueError(f"Filtros invalidos (<= 0) para {sym}")

        return cls(
            symbol=sym,
            step_size=step_size,
            min_qty=min_qty,
            max_qty=max_qty,
            tick_size=tick_size,
            min_price=min_price,
            max_price=max_price,
            min_notional=min_notional,
            apply_min_to_market=apply_market,
        )


@dataclass(frozen=True)
class OrderValidationResult:
    ok: bool
    reason: str | None
    symbol: str
    side: str
    qty: Decimal
    price: Decimal | None
    notional: Decimal


def _to_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, str)):
        try:
            dec = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"Decimal invalido em {label}: {value!r}") from exc
    else:
        raise ValueError(f"Tipo nao suportado em {label}: {type(value).__name__}")

    if not dec.is_finite():
        raise ValueError(f"Decimal nao finito em {label}: {value!r}")
    return dec


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    value = _to_decimal(value, "value")
    step = _to_decimal(step, "step")
    if step <= 0:
        raise ValueError("step deve ser > 0")
    steps = (value / step).to_integral_value(rounding=ROUND_DOWN)
    quantized = steps * step
    return quantized.normalize() if quantized != 0 else Decimal("0")


def format_decimal(value: Decimal) -> str:
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def validate_and_quantize_order(
    filters: SymbolFilters,
    *,
    side: str,
    raw_qty: Decimal | str,
    ref_price: Decimal | str,
    order_type: str = "MARKET",
) -> OrderValidationResult:
    side_u = side.strip().upper()
    if side_u not in {"BUY", "SELL"}:
        return OrderValidationResult(False, "invalid_side", filters.symbol, side_u, Decimal("0"), None, Decimal("0"))

    qty = floor_to_step(_to_decimal(raw_qty, "raw_qty"), filters.step_size)
    price_dec = _to_decimal(ref_price, "ref_price")
    if price_dec <= 0:
        return OrderValidationResult(False, "invalid_ref_price", filters.symbol, side_u, qty, None, Decimal("0"))

    quantized_price: Decimal | None = None
    if order_type.strip().upper() != "MARKET":
        quantized_price = floor_to_step(price_dec, filters.tick_size)
        if quantized_price < filters.min_price:
            return OrderValidationResult(False, "min_price", filters.symbol, side_u, qty, quantized_price, Decimal("0"))
        if filters.max_price is not None and quantized_price > filters.max_price:
            return OrderValidationResult(False, "max_price", filters.symbol, side_u, qty, quantized_price, Decimal("0"))
        effective_price = quantized_price
    else:
        effective_price = price_dec

    if qty <= 0 or qty < filters.min_qty:
        return OrderValidationResult(False, "min_qty", filters.symbol, side_u, qty, quantized_price, Decimal("0"))
    if filters.max_qty is not None and qty > filters.max_qty:
        return OrderValidationResult(False, "max_qty", filters.symbol, side_u, qty, quantized_price, Decimal("0"))

    notional = qty * effective_price
    check_notional = True if order_type.strip().upper() != "MARKET" else filters.apply_min_to_market
    if check_notional and notional < filters.min_notional:
        return OrderValidationResult(False, "min_notional", filters.symbol, side_u, qty, quantized_price, notional)

    return OrderValidationResult(True, None, filters.symbol, side_u, qty, quantized_price, notional)


def build_client_order_id(
    *,
    symbol: str,
    interval: str,
    strategy: str,
    side: str,
    bar_open_ms: int,
    prefix: str = "aps",
) -> str:
    canonical = "|".join([
        symbol.strip().upper(),
        interval.strip().lower(),
        strategy.strip().upper(),
        side.strip().upper(),
        str(int(bar_open_ms)),
    ])
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix)[:8] or "aps"
    client_id = f"{clean_prefix}_{digest}"
    if not _SAFE_ID_RE.match(client_id):
        raise ValueError(f"newClientOrderId invalido: {client_id!r}")
    return client_id
