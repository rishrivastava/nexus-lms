import time
import threading
from typing import Any, Optional


class TTLCache:
    """Thread-safe in-memory TTL cache for high-concurrency read scaling."""

    def __init__(self, default_ttl: float = 15.0, max_size: int = 10000):
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()
        self.default_ttl = default_ttl
        self.max_size = max_size

    def get(self, key: str) -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            expires_at, value = item
            if now >= expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        ttl_val = self.default_ttl if ttl is None else ttl
        expires_at = time.monotonic() + ttl_val
        with self._lock:
            if len(self._store) >= self.max_size:
                # Evict expired entries first, else oldest 10%
                now = time.monotonic()
                expired = [k for k, (exp, _) in self._store.items() if now >= exp]
                for k in expired:
                    del self._store[k]
                if len(self._store) >= self.max_size:
                    to_remove = list(self._store.keys())[: max(1, self.max_size // 10)]
                    for k in to_remove:
                        del self._store[k]
            self._store[key] = (expires_at, value)

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def invalidate_prefix(self, prefix: str) -> None:
        with self._lock:
            keys = [k for k in self._store.keys() if k.startswith(prefix)]
            for k in keys:
                del self._store[k]

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


# Shared high-concurrency caches
settings_cache = TTLCache(default_ttl=15.0, max_size=64)
auth_user_cache = TTLCache(default_ttl=10.0, max_size=12000)
analytics_cache = TTLCache(default_ttl=20.0, max_size=500)

# Write-behind heartbeat buffer (prevents 3,000-user write contention on SQLite)
_heartbeat_lock = threading.Lock()
_pending_heartbeats: dict[int, float] = {}
_last_written_heartbeat: dict[int, float] = {}


def record_heartbeat(user_id: int) -> None:
    """Buffers active heartbeat timestamps in memory; flushed in batches to DB."""
    if not user_id:
        return
    now = time.time()
    with _heartbeat_lock:
        last = _last_written_heartbeat.get(user_id, 0.0)
        # Only queue DB write if user hasn't been flushed in the last 30s
        if now - last >= 30.0:
            _pending_heartbeats[user_id] = now


def drain_pending_heartbeats() -> list[int]:
    """Atomically drains buffered user IDs ready for batch DB update."""
    now = time.time()
    with _heartbeat_lock:
        if not _pending_heartbeats:
            return []
        user_ids = list(_pending_heartbeats.keys())
        for uid in user_ids:
            _last_written_heartbeat[uid] = now
        _pending_heartbeats.clear()
        return user_ids


def invalidate_user_cache(user_id_str: Optional[str] = None) -> None:
    if user_id_str:
        auth_user_cache.invalidate_prefix(f"user:{user_id_str}:")
    else:
        auth_user_cache.clear()
