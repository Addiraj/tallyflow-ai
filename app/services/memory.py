import json
from collections import defaultdict

from app.config import settings


class ConversationMemoryStore:
    """Short-term session memory backed by Redis with an in-memory fallback."""

    def __init__(self, redis_url: str | None = None, max_turns: int = 8) -> None:
        self.max_turns = max_turns
        self._fallback: dict[str, list[dict[str, str]]] = defaultdict(list)
        self._redis = None
        url = redis_url or settings.redis_url
        if url:
            try:
                import redis

                client = redis.from_url(url, decode_responses=True, socket_connect_timeout=0.5)
                client.ping()
                self._redis = client
            except Exception:
                self._redis = None

    def _key(self, company_id: str, session_id: str) -> str:
        return f"tallyflow:mem:{company_id}:{session_id}"

    def get_history(self, company_id: str, session_id: str) -> list[dict[str, str]]:
        key = self._key(company_id, session_id)
        if self._redis is not None:
            try:
                raw = self._redis.lrange(key, -self.max_turns, -1)
                return [json.loads(item) for item in raw]
            except Exception:
                pass
        return list(self._fallback[key][-self.max_turns :])

    def append_turn(self, company_id: str, session_id: str, role: str, content: str) -> None:
        key = self._key(company_id, session_id)
        entry = {"role": role, "content": content}
        if self._redis is not None:
            try:
                self._redis.rpush(key, json.dumps(entry))
                self._redis.ltrim(key, -self.max_turns, -1)
                self._redis.expire(key, 86400)
                return
            except Exception:
                pass
        self._fallback[key].append(entry)
        if len(self._fallback[key]) > self.max_turns:
            self._fallback[key] = self._fallback[key][-self.max_turns :]
