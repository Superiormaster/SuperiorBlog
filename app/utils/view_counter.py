import os
import hashlib
import logging

import redis

from app.extensions import cache

logger = logging.getLogger(__name__)

VIEW_TTL = 60 * 60 * 24

PENDING_VIEWS_KEY = "superiornews:pending_article_views"
BATCH_SET_KEY = "superiornews:article_view_batches"


_redis_client = None


def get_redis_client():

    global _redis_client

    if _redis_client is None:

        redis_url = os.getenv("REDIS_URL")

        if not redis_url:
            raise RuntimeError("REDIS_URL is not configured.")

        _redis_client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            retry_on_timeout=True,
            health_check_interval=30,
        )

    return _redis_client


# Deduplication and increment happen atomically.
RECORD_VIEW_SCRIPT = """
local added = redis.call(
    'SET',
    KEYS[1],
    '1',
    'NX',
    'EX',
    ARGV[1]
)

if added then
    redis.call(
        'HINCRBY',
        KEYS[2],
        ARGV[2],
        1
    )

    return 1
end

return 0
"""


def record_article_view(session_id, post_id):

    if not session_id or not post_id:
        return False

    raw_key = f"{session_id}:{post_id}"

    hashed_key = hashlib.sha256(
        raw_key.encode("utf-8")
    ).hexdigest()

    dedupe_key = f"superiornews:article_view:{hashed_key}"

    try:

        client = get_redis_client()

        result = client.eval(
            RECORD_VIEW_SCRIPT,
            2,
            dedupe_key,
            PENDING_VIEWS_KEY,
            VIEW_TTL,
            str(post_id),
        )

        return bool(result)

    except Exception:

        logger.exception(
            "Redis article view tracking failed."
        )

        raise


def get_pending_views(post_id):

    try:

        client = get_redis_client()

        value = client.hget(
            PENDING_VIEWS_KEY,
            str(post_id),
        )

        return int(value or 0)

    except Exception:

        logger.exception(
            "Could not retrieve pending article views."
        )

        return 0