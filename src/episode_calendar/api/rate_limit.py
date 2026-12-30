"""SlowAPI configuration for unauthenticated security-sensitive routes."""

from __future__ import annotations

from slowapi import Limiter
from slowapi.util import get_remote_address

# SlowAPI's default memory storage is intentionally used while this service runs as a
# single Cloud Run instance. It is not horizontally scalable: each instance would have
# independent counters and therefore its own effective quota. If the service scales out,
# replace this with a shared Redis or Memcached storage backend before relying on these
# limits as a distributed control.
auth_rate_limiter = Limiter(
    key_func=get_remote_address,
    storage_uri="memory://",
    headers_enabled=True,
)
