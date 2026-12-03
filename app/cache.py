"""Short-lived dashboard cache and per-user Redis token bucket."""
import json
import os
import time
from threading import Lock

_rate_memory = {}
_lock = Lock()
_redis = None


def _client():
    global _redis
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    if _redis is None:
        import redis
        _redis = redis.Redis.from_url(url, decode_responses=True)
    return _redis


def cache_get(key: str):
    client = _client()
    if client:
        value = client.get("cache:" + key)
        return json.loads(value) if value else None
    # The dashboard cache is deliberately disabled without Redis. The local
    # process limiter below remains available as a best-effort dev fallback.
    return None


def cache_set(key: str, value, ttl: int = 30):
    client = _client()
    if client:
        client.setex("cache:" + key, ttl, json.dumps(value, default=str))
        return
    # No shared cache backend is configured.
    return None


def cache_delete_prefix(prefix: str):
    client = _client()
    if client:
        keys = list(client.scan_iter(match="cache:" + prefix + "*", count=100))
        if keys:
            client.delete(*keys)
        return
    return None


_TOKEN_BUCKET = """
local row = redis.call('HMGET', KEYS[1], 'tokens', 'updated')
local tokens = tonumber(row[1]) or tonumber(ARGV[1])
local updated = tonumber(row[2]) or tonumber(ARGV[3])
tokens = math.min(tonumber(ARGV[1]), tokens + (tonumber(ARGV[3]) - updated) * tonumber(ARGV[2]))
if tokens < 1 then return 0 end
redis.call('HMSET', KEYS[1], 'tokens', tokens - 1, 'updated', ARGV[3])
redis.call('EXPIRE', KEYS[1], 120)
return 1
"""


def consume_user_token(user_id: str, capacity: int = 60, refill_per_second: float = 1.0,
                       namespace: str = "default") -> bool:
    now = time.time()
    client = _client()
    if client:
        return bool(client.eval(_TOKEN_BUCKET, 1, f"rate:{namespace}:{user_id}", capacity, refill_per_second, now))
    key = f"rate:{namespace}:{user_id}"
    with _lock:
        tokens, updated = _rate_memory.get(key, (capacity, now))
        tokens = min(capacity, tokens + max(0, now - updated) * refill_per_second)
        if tokens < 1:
            _rate_memory[key] = (tokens, now)
            return False
        _rate_memory[key] = (tokens - 1, now)
        return True
