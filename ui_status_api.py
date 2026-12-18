from __future__ import annotations

import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = os.environ.get("BOT_DB_PATH", os.path.expanduser("~/bot_trade/testnet.db"))
SOURCE_LABEL = os.environ.get("BOT_SOURCE_LABEL", "testnet.db")
ACTIVE_SYMBOL = os.environ.get("BOT_SYMBOL", "SOLUSDT")
ACTIVE_INTERVAL = os.environ.get("BOT_INTERVAL", "1d")
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"


def read_db_status(db_path: str = DB_PATH) -> dict:
    now_ms = int(time.time() * 1000)
    if not os.path.exists(db_path):
        return {
            "ok": False,
            "source_db": SOURCE_LABEL,
            "symbol": ACTIVE_SYMBOL,
            "interval": ACTIVE_INTERVAL,
            "dry_run": DRY_RUN,
            "integrity": "missing",
            "blocked_by_ambiguous": False,
            "counts": {},
            "recent_intents": [],
            "updated_at_ms": now_ms,
        }

    uri = f"file:{os.path.abspath(db_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]

        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        counts = {}
        recent = []
        if "order_intents" in tables:
            for row in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM order_intents GROUP BY status;"
            ).fetchall():
                counts[row["status"]] = row["cnt"]

            recent = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT client_order_id, symbol, side, qty, price, status,
                           exchange_status, last_error, updated_at_ms
                    FROM order_intents
                    ORDER BY updated_at_ms DESC
                    LIMIT 15;
                    """
                ).fetchall()
            ]

        ambiguous_count = counts.get("ambiguous", 0)
        open_count = counts.get("open", 0)
        return {
            "ok": integrity == "ok",
            "source_db": SOURCE_LABEL,
            "journal_mode": journal,
            "symbol": ACTIVE_SYMBOL,
            "interval": ACTIVE_INTERVAL,
            "dry_run": DRY_RUN,
            "integrity": integrity,
            "blocked_by_ambiguous": ambiguous_count > 0,
            "open_orders": open_count,
            "counts": counts,
            "recent_intents": recent,
            "updated_at_ms": now_ms,
        }
    finally:
        conn.close()


ALLOWED_ORIGIN = "http://127.0.0.1:8080"


def _set_cors_headers(handler, status_code: int, content_type: str = "application/json; charset=utf-8") -> None:
    handler.send_response(status_code)
    origin = handler.headers.get("Origin", "")
    if origin == ALLOWED_ORIGIN:
        handler.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        handler.send_header("Vary", "Origin")
    handler.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Type", content_type)
    handler.end_headers()


class Handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self) -> None:
        if self.path.split("?", 1)[0] == "/api/status":
            _set_cors_headers(self, 204)
        else:
            self.send_error(404)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/status":
            self.send_response(404)
            self.end_headers()
            return

        qs = parse_qs(parsed.query)
        requested_db = qs.get("db", [DB_PATH])[0]
        allowed_dbs = {
            os.path.abspath(os.path.expanduser("~/bot_trade/testnet.db")),
            os.path.abspath(os.path.expanduser("~/bot_trade/bot_trade.db")),
        }
        target_db = (
            os.path.abspath(os.path.expanduser(requested_db))
            if os.path.abspath(os.path.expanduser(requested_db)) in allowed_dbs
            else DB_PATH
        )

        payload = read_db_status(target_db)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        self.send_response(200)
        origin = self.headers.get("Origin", "")
        if origin == ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 8081), Handler)
    print(f"[OK] ui_status_api em http://127.0.0.1:8081/api/status (db={DB_PATH})")
    server.serve_forever()


if __name__ == "__main__":
    main()
