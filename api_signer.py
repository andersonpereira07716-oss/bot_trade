import os as _os
from signer_guard import (
    SignerAuthError as _SignerAuthError,
    SignerEndpointError as _SignerEndpointError,
    build_signed_payload as _build_signed_payload,
    verify_bot_api_key as _verify_bot_api_key,
)

def _signer_guard_sign(headers_dict, body_dict):
    if not _os.environ.get("BOT_API_KEY") and _os.path.exists(".env.testnet"):
        with open(".env.testnet", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                _v = _v.strip().strip("\"").strip("'")
                _os.environ.setdefault(_k.strip(), _v)
    try:
        api_key = next((v for k, v in headers_dict.items() if k.lower() == "x-api-key"), None)
        _verify_bot_api_key(api_key)
        secret = (
            _os.environ.get("BINANCE_TESTNET_API_SECRET", "").strip()
            or _os.environ.get("BINANCE_API_SECRET", "").strip()
        )
        payload = _build_signed_payload(
            body_dict.get("endpoint", ""),
            body_dict.get("params") or {},
            secret,
        )
        print(f"[SIGNER] OK endpoint={payload['endpoint']}", flush=True)
        return 200, payload
    except _SignerAuthError as exc:
        print(f"[SIGNER] AUTH_FAIL: {exc}", flush=True)
        return 401, {"error": str(exc)}
    except (_SignerEndpointError, ValueError, RuntimeError) as exc:
        print(f"[SIGNER] REJECT: {exc}", flush=True)
        return 400, {"error": str(exc)}

import hashlib
import hmac
import json
import os
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode
import requests

HOST = "127.0.0.1"
PORT = 8090
API_KEY_AUTH = os.environ.get("BOT_API_KEY", "").strip()
BINANCE_KEY = os.environ.get("BINANCE_API_KEY", "").strip()
BINANCE_SECRET = os.environ.get("BINANCE_API_SECRET", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"
RATE_WINDOW = defaultdict(list)

def rate_limited(ip: str, limit: int = 20, window_s: int = 60) -> bool:
    now = time.time()
    RATE_WINDOW[ip] = [t for t in RATE_WINDOW[ip] if now - t < window_s]
    if len(RATE_WINDOW[ip]) >= limit:
        return True
    RATE_WINDOW[ip].append(now)
    return False

def sign_query(params: dict, secret: str) -> str:
    query = urlencode(params)
    sig = hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={sig}"

class SignerHandler(BaseHTTPRequestHandler):
    def _json(self, code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == '/sign':
            import json
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            try:
                body = json.loads(raw.decode('utf-8') or '{}')
            except Exception:
                body = {}
            status, out = _signer_guard_sign(dict(self.headers), body)
            data = json.dumps(out).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        client_ip = self.client_address[0]
        if rate_limited(client_ip):
            return self._json(429, {"error": "rate_limit"})
        provided_key = (self.headers.get("X-API-Key") or "").strip()
        if not API_KEY_AUTH or not provided_key or not hmac.compare_digest(provided_key, API_KEY_AUTH):
            return self._json(401, {"error": "unauthorized"})
        if self.path != "/order":
            return self._json(404, {"error": "not_found"})

        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 4096:
            return self._json(400, {"error": "invalid_body"})

        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            symbol = str(data.get("symbol", "")).upper()
            side = str(data.get("side", "")).upper()
            qty = float(data.get("quantity", 0))
            if symbol not in {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"} or side not in {"BUY", "SELL"} or qty <= 0:
                return self._json(400, {"error": "invalid_params"})

            if DRY_RUN or not BINANCE_KEY or not BINANCE_SECRET:
                return self._json(200, {"status": "dry_run", "symbol": symbol, "side": side, "quantity": qty})

            params = {
                "symbol": symbol,
                "side": side,
                "type": "MARKET",
                "quantity": f"{qty:.6f}",
                "timestamp": int(time.time() * 1000),
                "recvWindow": 5000,
            }
            signed_qs = sign_query(params, BINANCE_SECRET)
            res = requests.post(
                f"{(os.environ.get('BINANCE_TESTNET_BASE_URL') or os.environ.get('BINANCE_BASE_URL') or 'https://api.binance.com').rstrip('/')}/api/v3/order?{signed_qs}",
                headers={"X-MBX-APIKEY": BINANCE_KEY},
                timeout=10,
            )
            return self._json(res.status_code, res.json())
        except Exception as exc:
            return self._json(500, {"error": str(exc)})

    def log_message(self, format, *args):
        return

if __name__ == "__main__":
    with ThreadingHTTPServer((HOST, PORT), SignerHandler) as srv:
        print(f"Signer HMAC ativo em http://{HOST}:{PORT} (DRY_RUN={DRY_RUN})")
        srv.serve_forever()
