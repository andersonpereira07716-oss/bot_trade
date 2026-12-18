import hashlib
import hmac
import os
from urllib.parse import urlencode

READ_ALLOWLIST = {
    "/api/v3/account",
    "/api/v3/openOrders",
    "/api/v3/myTrades",
}

ORDER_ALLOWLIST = {
    "/api/v3/order/test",
    "/api/v3/order",
}


class SignerAuthError(PermissionError):
    pass


class SignerEndpointError(ValueError):
    pass


def allowed_endpoints() -> set[str]:
    allowed = set(READ_ALLOWLIST)
    if os.environ.get("SIGNER_ALLOW_ORDERS", "0") == "1":
        allowed |= ORDER_ALLOWLIST
    extra = os.environ.get("SIGNER_EXTRA_ENDPOINTS", "").strip()
    if extra:
        for item in extra.split(","):
            ep = item.strip()
            if ep.startswith("/api/v3/"):
                allowed.add(ep)
    return allowed


def verify_bot_api_key(provided_key: str | None) -> None:
    expected = os.environ.get("BOT_API_KEY", "").strip()
    if not expected:
        raise SignerAuthError("BOT_API_KEY nao configurada no signer.")
    if not provided_key or not hmac.compare_digest(provided_key.strip(), expected):
        raise SignerAuthError("X-API-Key invalida ou ausente.")


def validate_endpoint(endpoint: str) -> str:
    ep = (endpoint or "").strip()
    if ep not in allowed_endpoints():
        raise SignerEndpointError(f"Endpoint nao permitido no /sign: {ep}")
    return ep


def build_signed_payload(endpoint: str, params: dict | None, secret: str) -> dict:
    ep = validate_endpoint(endpoint)
    if not secret:
        raise RuntimeError("BINANCE_TESTNET_API_SECRET ausente no signer.")

    clean_params = {str(k): str(v) for k, v in (params or {}).items() if v is not None}
    if "timestamp" not in clean_params:
        raise ValueError("Parametro obrigatorio ausente: timestamp")

    ordered_items = sorted(clean_params.items())
    query_string = urlencode(ordered_items)
    signature = hmac.new(
        secret.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return {
        "endpoint": ep,
        "query_string": f"{query_string}&signature={signature}",
        "signature": signature,
    }
