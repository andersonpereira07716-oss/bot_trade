from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from unittest import mock
import urllib.parse

from ambiguous_resolver import ensure_order_intents_table, resolve_ambiguous_orders


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: object) -> None:
        self._status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestAmbiguousResolver(unittest.TestCase):
    def test_resolves_open_filled_and_keeps_pending_ambiguous_with_notify(self) -> None:
        alerts: list[str] = []

        with tempfile.NamedTemporaryFile(suffix=".db") as tf:
            conn = sqlite3.connect(tf.name)
            ensure_order_intents_table(conn)
            now = 1765929600000
            conn.executemany(
                """
                INSERT INTO order_intents
                (client_order_id, symbol, side, qty, price, status, updated_at_ms)
                VALUES (?, 'SOLUSDT', 'BUY', '0.5', NULL, ?, ?)
                """,
                [
                    ("aps_open_1", "submitted", now),
                    ("aps_filled_2", "ambiguous", now + 1),
                    ("aps_missing_3", "ambiguous", now + 2),
                ],
            )
            conn.commit()
            conn.close()

            def fake_urlopen(req, timeout=5.0):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                parsed = urllib.parse.urlparse(url)
                qs = urllib.parse.parse_qs(parsed.query)

                # Chamada ao signer local (127.0.0.1:8090/sign)
                if parsed.netloc == "127.0.0.1:8090" and parsed.path == "/sign":
                    body = json.loads(req.data.decode("utf-8"))
                    ep = body["endpoint"]
                    params = body["params"]
                    if ep == "/api/v3/openOrders":
                        return _FakeHTTPResponse(200, {"query_string": "symbol=SOLUSDT&signature=s_open"})
                    if ep == "/api/v3/allOrders":
                        orig = params.get("origClientOrderId", "")
                        encoded = urllib.parse.quote(f"symbol=SOLUSDT&origClientOrderId={orig}&signature=s_all")
                        return _FakeHTTPResponse(200, {"query_string": f"symbol=SOLUSDT&origClientOrderId={orig}&signature=s_all"})
                    raise AssertionError(f"Endpoint inesperado no signer: {ep}")

                # Chamadas à Binance Testnet
                if parsed.path == "/api/v3/openOrders":
                    return _FakeHTTPResponse(
                        200,
                        [{"orderId": 101, "clientOrderId": "aps_open_1", "status": "NEW"}],
                    )
                if parsed.path == "/api/v3/allOrders":
                    orig = (qs.get("origClientOrderId") or [""])[0]
                    if orig == "aps_filled_2":
                        return _FakeHTTPResponse(
                            200,
                            [{"orderId": 202, "clientOrderId": "aps_filled_2", "status": "FILLED"}],
                        )
                    return _FakeHTTPResponse(200, [])

                raise AssertionError(f"URL inesperada: {url}")

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                summary = resolve_ambiguous_orders(
                    db_path=tf.name,
                    symbol="SOLUSDT",
                    signer_url="http://127.0.0.1:8090",
                    signer_api_key="test-bot-key",
                    binance_base_url="https://testnet.binance.vision",
                    binance_api_key="test-bn-key",
                    notify_fn=alerts.append,
                )

            self.assertEqual(summary.checked, 3)
            self.assertEqual(summary.resolved_open, 1)
            self.assertEqual(summary.resolved_terminal, 1)
            self.assertEqual(summary.still_ambiguous, 1)
            self.assertEqual(len(alerts), 1)
            self.assertIn("aps_missing_3", alerts[0])

            conn = sqlite3.connect(tf.name)
            rows = dict(conn.execute("SELECT client_order_id, status FROM order_intents").fetchall())
            errs = dict(conn.execute("SELECT client_order_id, last_error FROM order_intents").fetchall())
            conn.close()

            self.assertEqual(rows["aps_open_1"], "open")
            self.assertEqual(rows["aps_filled_2"], "acked")
            self.assertEqual(rows["aps_missing_3"], "ambiguous")
            self.assertIsNotNone(errs["aps_missing_3"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
