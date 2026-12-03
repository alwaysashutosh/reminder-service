"""Small Redis-backed delivery queue with an in-memory development fallback."""
import os
from collections import deque
from threading import Lock


class MemoryQueue:
    def __init__(self):
        self.ready = deque()
        self.dead = deque()
        self.lock = Lock()

    def enqueue(self, event_id: int, kind: str = "delivery") -> None:
        with self.lock:
            self.ready.append(f"{kind}:{event_id}")

    def dequeue(self):
        with self.lock:
            return self.ready.popleft() if self.ready else None

    def ack(self, job) -> None:
        return None

    def dead_letter(self, event_id: int) -> None:
        with self.lock:
            self.dead.append(event_id)

    def depth(self) -> int:
        with self.lock:
            return len(self.ready)


class RedisQueue:
    def __init__(self, url: str):
        import redis
        self.client = redis.Redis.from_url(url, decode_responses=True)
        self.ready_key = "reminders:ready"
        self.processing_key = "reminders:processing"
        self.leases_key = "reminders:leases"
        self.dead_key = "reminders:dead"

    def enqueue(self, event_id: int, kind: str = "delivery") -> None:
        self.client.rpush(self.ready_key, f"{kind}:{event_id}")

    def dequeue(self):
        # Requeue abandoned deliveries after a two-minute visibility lease.
        return self.client.eval("""
          local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', ARGV[1])
          for _, job in ipairs(expired) do
            if redis.call('LREM', KEYS[2], 1, job) == 1 then redis.call('RPUSH', KEYS[1], job) end
            redis.call('ZREM', KEYS[3], job)
          end
          local job = redis.call('RPOPLPUSH', KEYS[1], KEYS[2])
          if job then redis.call('ZADD', KEYS[3], ARGV[2], job) end
          return job
        """, 3, self.ready_key, self.processing_key, self.leases_key,
          __import__('time').time(), __import__('time').time() + 120)

    def ack(self, job) -> None:
        self.client.eval("redis.call('LREM', KEYS[1], 1, ARGV[1]); redis.call('ZREM', KEYS[2], ARGV[1]); return 1",
                         2, self.processing_key, self.leases_key, job)

    def dead_letter(self, event_id: int) -> None:
        self.client.rpush(self.dead_key, event_id)

    def depth(self) -> int:
        return self.client.llen(self.ready_key)


_memory_queue = MemoryQueue()
_redis_queue = None


def get_queue():
    global _redis_queue
    url = os.getenv("REDIS_URL")
    if not url:
        return _memory_queue
    if _redis_queue is None:
        _redis_queue = RedisQueue(url)
    return _redis_queue
