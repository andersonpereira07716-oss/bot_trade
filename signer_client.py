from __future__ import annotations

from dataclasses import dataclass
import json
import random
import time
from typing import Any, Mapping
import urllib.error
import urllib.request


@dataclass(frozen=True)
class SignerResponse:
    status: int
    ok: bool
    classification: str  # ok | client_error | auth_error | rate_limit | transient_error
    payload: dict[str, Any] | list[Any] | str
    attempts: int
    retry_after_s: float | None = None


def _parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    if not headers:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw.strip())
        return max(0.0, min(val, 120.0))
    except ValueError:
        return None


def _decode_body(raw: bytes) -> dict[str, Any] | list[Any] | str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            return parsed
        return text
    except json.JSONDecodeError:
        return text


def _compute_backoff_s(
    attempt: int,
    *,
    base_delay_s: float,
    max_delay_s: float,
    retry_after_s: float | None,
) -> float:
    exp_delay = min(max_delay_s, base_delay_s * (2 ** max(0, attempt - 1)))
    jitter = random.uniform(0.0, exp_delay * 0.25)
    delay = exp_delay + jitter
    if retry_after_s is not None:
        delay = max(delay, min(max_delay_s, retry_after_s))
    return delay


def post_signer_json(
    *,
    signer_url: str,
    path: str,
    api_key: str,
    body: Mapping[str, Any],
    timeout_s: float = 5.0,
    max_retries: int = 3,
    base_delay_s: float = 0.4,
    max_delay_s: float = 8.0,
    sleep_fn: Any = time.sleep,
) -> SignerResponse:
    url = f"{signer_url.rstrip('/')}/{path.lstrip('/')}"
    payload_bytes = json.dumps(dict(body), separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-API-Key": api_key,
    }

    attempts = 0
    while True:
        attempts += 1
        req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = int(resp.getcode() or 200)
                decoded = _decode_body(resp.read())
                return SignerResponse(
                    status=status,
                    ok=200 <= status < 300,
                    classification="ok",
                    payload=decoded,
                    attempts=attempts,
                )
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            decoded = _decode_body(exc.read() if exc.fp else b"")
            retry_after = _parse_retry_after(dict(exc.headers) if exc.headers else None)

            if status in (401, 403):
                return SignerResponse(status, False, "auth_error", decoded, attempts, retry_after)

            if status == 400:
                return SignerResponse(status, False, "client_error", decoded, attempts, retry_after)

            if status in (429, 418):
                if attempts > max_retries:
                    return SignerResponse(status, False, "rate_limit", decoded, attempts, retry_after)
                sleep_fn(
                    _compute_backoff_s(
                        attempts,
                        base_delay_s=max(base_delay_s, 1.0),
                        max_delay_s=max_delay_s,
                        retry_after_s=retry_after,
                    )
                )
                continue

            if status >= 500:
                if attempts > max_retries:
                    return SignerResponse(status, False, "transient_error", decoded, attempts, retry_after)
                sleep_fn(
                    _compute_backoff_s(
                        attempts,
                        base_delay_s=base_delay_s,
                        max_delay_s=max_delay_s,
                        retry_after_s=retry_after,
                    )
                )
                continue

            return SignerResponse(status, False, "client_error", decoded, attempts, retry_after)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempts > max_retries:
                return SignerResponse(
                    status=0,
                    ok=False,
                    classification="transient_error",
                    payload={"error": type(exc).__name__, "detail": str(exc)},
                    attempts=attempts,
                )
            sleep_fn(
                _compute_backoff_s(
                    attempts,
                    base_delay_s=base_delay_s,
                    max_delay_s=max_delay_s,
                    retry_after_s=None,
                )
            )
