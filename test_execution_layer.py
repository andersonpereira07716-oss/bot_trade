from __future__ import annotations

from decimal import Decimal
import io
import json
import unittest
from unittest import mock
import urllib.error

from order_filters import (
    SymbolFilters,
    build_client_order_id,
    floor_to_step,
    format_decimal,
    validate_and_quantize_order,
)
from signer_client import post_signer_json


def _sample_exchange_info(notional_type: str = "NOTIONAL", min_notional: str = "5.0") -> dict:
    return {
        "symbols": [
            {
                "symbol": "SOLUSDT",
                "filters": [
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.01", "maxQty": "1000"},
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "50000"},
                    {"filterType": notional_type, "minNotional": min_notional, "applyMinToMarket": True},
                ],
            }
        ]
    }


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict | list | str, headers: dict[str, str] | None = None) -> None:
        self._status = status
        self._raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        self.headers = headers or {}

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def _http_error(code: int, body: dict | str, retry_after: str | None = None) -> urllib.error.HTTPError:
    raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
    hdrs = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError(
        url="http://127.0.0.1:8090/sign",
        code=code,
        msg=f"HTTP {code}",
        hdrs=hdrs,  # type: ignore[arg-type]
        fp=io.BytesIO(raw),
    )


class TestOrderFilters(unittest.TestCase):
    def test_floor_to_step_uses_round_down_without_float_drift(self) -> None:
        self.assertEqual(format_decimal(floor_to_step(Decimal("0.1299"), Decimal("0.001"))), "0.129")
        self.assertEqual(format_decimal(floor_to_step(Decimal("185.379"), Decimal("0.01"))), "185.37")

    def test_exchange_info_supports_notional_and_min_notional(self) -> None:
        f_notional = SymbolFilters.from_exchange_info(_sample_exchange_info("NOTIONAL", "5.0"), "SOLUSDT")
        f_min_notional = SymbolFilters.from_exchange_info(_sample_exchange_info("MIN_NOTIONAL", "10.0"), "SOLUSDT")
        self.assertEqual(f_notional.min_notional, Decimal("5.0"))
        self.assertEqual(f_min_notional.min_notional, Decimal("10.0"))

    def test_validate_market_order_checks_qty_and_notional(self) -> None:
        filters = SymbolFilters.from_exchange_info(_sample_exchange_info("NOTIONAL", "10.0"), "SOLUSDT")

        ok = validate_and_quantize_order(
            filters, side="BUY", raw_qty="0.2599", ref_price="100.00", order_type="MARKET"
        )
        self.assertTrue(ok.ok)
        self.assertEqual(format_decimal(ok.qty), "0.259")
        self.assertEqual(ok.notional, Decimal("25.9"))

        low_qty = validate_and_quantize_order(
            filters, side="BUY", raw_qty="0.005", ref_price="5000.00", order_type="MARKET"
        )
        self.assertFalse(low_qty.ok)
        self.assertEqual(low_qty.reason, "min_qty")

        low_notional = validate_and_quantize_order(
            filters, side="BUY", raw_qty="0.05", ref_price="100.00", order_type="MARKET"
        )
        self.assertFalse(low_notional.ok)
        self.assertEqual(low_notional.reason, "min_notional")

    def test_validate_limit_order_quantizes_tick_size(self) -> None:
        filters = SymbolFilters.from_exchange_info(_sample_exchange_info("NOTIONAL", "10.0"), "SOLUSDT")
        res = validate_and_quantize_order(
            filters, side="SELL", raw_qty="0.5", ref_price="185.379", order_type="LIMIT"
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.price, Decimal("185.37"))

    def test_new_client_order_id_deterministic_and_bounded(self) -> None:
        cid1 = build_client_order_id(
            symbol="SOLUSDT", interval="1d", strategy="MA_CROSS", side="BUY", bar_open_ms=1765929600000
        )
        cid2 = build_client_order_id(
            symbol="solusdt", interval="1D", strategy="ma_cross", side="buy", bar_open_ms=1765929600000
        )
        cid_other_side = build_client_order_id(
            symbol="SOLUSDT", interval="1d", strategy="MA_CROSS", side="SELL", bar_open_ms=1765929600000
        )
        self.assertEqual(cid1, cid2)
        self.assertNotEqual(cid1, cid_other_side)
        self.assertLessEqual(len(cid1), 36)


class TestSignerClient(unittest.TestCase):
    def setUp(self) -> None:
        self.client_id = build_client_order_id(
            symbol="SOLUSDT", interval="1d", strategy="MA_CROSS", side="BUY", bar_open_ms=1765929600000
        )
        self.body = {
            "endpoint": "/api/v3/order",
            "params": {"symbol": "SOLUSDT", "newClientOrderId": self.client_id},
        }

    def test_400_does_not_retry(self) -> None:
        sleeps: list[float] = []
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(400, {"code": -1013, "msg": "NOTIONAL"})) as m:
            resp = post_signer_json(
                signer_url="http://127.0.0.1:8090",
                path="/sign",
                api_key="test-key",
                body=self.body,
                max_retries=3,
                sleep_fn=sleeps.append,
            )
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.classification, "client_error")
        self.assertEqual(resp.attempts, 1)
        self.assertEqual(m.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_401_does_not_retry(self) -> None:
        sleeps: list[float] = []
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(401, {"msg": "unauthorized"})) as m:
            resp = post_signer_json(
                signer_url="http://127.0.0.1:8090",
                path="/sign",
                api_key="bad-key",
                body=self.body,
                max_retries=3,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(resp.classification, "auth_error")
        self.assertEqual(resp.attempts, 1)
        self.assertEqual(m.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_429_retries_with_retry_after_and_preserves_client_order_id(self) -> None:
        sleeps: list[float] = []
        seen_ids: list[str] = []

        def fake_urlopen(req, timeout=5.0):
            payload = json.loads(req.data.decode("utf-8"))
            seen_ids.append(payload["params"]["newClientOrderId"])
            if len(seen_ids) == 1:
                raise _http_error(429, {"msg": "too many requests"}, retry_after="2")
            return _FakeHTTPResponse(200, {"query_string": "symbol=SOLUSDT&signature=abc"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp = post_signer_json(
                signer_url="http://127.0.0.1:8090",
                path="/sign",
                api_key="test-key",
                body=self.body,
                max_retries=3,
                sleep_fn=sleeps.append,
            )
        self.assertTrue(resp.ok)
        self.assertEqual(resp.attempts, 2)
        self.assertEqual(seen_ids, [self.client_id, self.client_id])
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 2.0)

    def test_5xx_exhausts_retries_as_transient_error(self) -> None:
        sleeps: list[float] = []
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(503, {"msg": "unavailable"})) as m:
            resp = post_signer_json(
                signer_url="http://127.0.0.1:8090",
                path="/sign",
                api_key="test-key",
                body=self.body,
                max_retries=2,
                sleep_fn=sleeps.append,
            )
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status, 503)
        self.assertEqual(resp.classification, "transient_error")
        self.assertEqual(resp.attempts, 3)  # 1 inicial + 2 retries
        self.assertEqual(m.call_count, 3)
        self.assertEqual(len(sleeps), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
