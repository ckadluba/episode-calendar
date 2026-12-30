"""Small in-process rate limiter for unauthenticated security-sensitive routes."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status


class InMemoryRateLimiter:
    """Apply a sliding-window limit per client and route.

    Cloud Run can scale to multiple instances, so this is deliberately a first line of
    defense rather than a replacement for a shared edge limiter such as Cloud Armor.
    """

    def __init__(self) -> None:
        self._requests: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(self, *, client: str, scope: str, limit: int, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (client, scope)
        async with self._lock:
            requests = self._requests[key]
            while requests and requests[0] <= cutoff:
                requests.popleft()
            if len(requests) >= limit:
                retry_after = max(1, int(requests[0] + window_seconds - now))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests",
                    headers={"Retry-After": str(retry_after)},
                )
            requests.append(now)

    def reset(self) -> None:
        """Clear tracked requests; intended for test isolation."""

        self._requests.clear()


auth_rate_limiter = InMemoryRateLimiter()


def client_identifier(request: Request) -> str:
    """Use the socket peer and avoid trusting spoofable forwarding headers."""

    return request.client.host if request.client is not None else "unknown"
