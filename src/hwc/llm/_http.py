from __future__ import annotations

import time
from typing import Any

import httpx

from ..errors import LLMError


def post_json(
    client: httpx.Client,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    max_retries: int,
    timeout_s: float,
) -> dict[str, Any]:
    delay = 1.0
    last = ""
    for attempt in range(max_retries + 1):
        try:
            r = client.post(url, json=payload, headers=headers, timeout=timeout_s)
        except httpx.TransportError as e:  # includes timeouts
            last = f"{type(e).__name__}: {e}"
        else:
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError as e:
                    raise LLMError(f"invalid JSON from {url}: {e}") from e
            last = f"HTTP {r.status_code}: {r.text[:300]}"
            if r.status_code not in (408, 409, 425, 429) and r.status_code < 500:
                raise LLMError(last)
        if attempt < max_retries:
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
    raise LLMError(f"request to {url} failed after {max_retries + 1} attempts: {last}")