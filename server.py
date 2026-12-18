import json
import sqlite3
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "bot_trade.db"
HOST = "127.0.0.1"
PORT = 8080

CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src https://api.binance.com http://127.0.0.1:8080; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)

class HardenedHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        if self.path == "/api/status":
            payload = {"db": False, "state": None, "recent_fills": []}
            if DB_PATH.exists():
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        st = conn.execute(
                            "SELECT balance_usdt, position_qty, entry_price, realized_pnl_today, last_day FROM state WHERE id=1"
                        ).fetchone()
                        fills = conn.execute(
                            "SELECT ts, symbol, side, qty, price, pnl FROM fills ORDER BY id DESC LIMIT 15"
                        ).fetchall()
                        payload = {
                            "db": True,
                            "state": {
                                "balance_usdt": st[0],
                                "position_qty": st[1],
                                "entry_price": st[2],
                                "realized_pnl_today": st[3],
                                "last_day": st[4],
                            } if st else None,
                            "recent_fills": [
                                {"ts": r[0], "symbol": r[1], "side": r[2], "qty": r[3], "price": r[4], "pnl": r[5]}
                                for r in fills
                            ],
                        }
                except Exception:
                    pass
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        super().end_headers()

    def log_message(self, format, *args):
        return

if __name__ == "__main__":
    with ThreadingHTTPServer((HOST, PORT), HardenedHandler) as httpd:
        print(f"Servidor seguro em http://{HOST}:{PORT}")
        httpd.serve_forever()
