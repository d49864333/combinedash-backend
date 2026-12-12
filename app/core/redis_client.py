from typing import Optional
import json
import redis
from app.config.settings import settings

_redis_client: Optional[redis.Redis] = None


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            password=settings.REDIS_PASSWORD or None,
            decode_responses=True,
            socket_connect_timeout=3,
        )
    return _redis_client


def is_redis_ready() -> bool:
    try:
        return bool(get_redis().ping())
    except Exception:
        return False


def cache_get_json(key: str):
    try:
        raw = get_redis().get(key)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def cache_set_json(key: str, value, ttl_seconds: int = 300) -> None:
    try:
        get_redis().set(key, json.dumps(value), ex=ttl_seconds)
    except Exception:
        pass
