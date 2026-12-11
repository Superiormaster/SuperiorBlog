import uuid
import logging

from datetime import datetime, UTC

from app.extensions import db, cache
from app.utils.view_counter import (
    get_redis_client,
    PENDING_VIEWS_KEY,
    BATCH_SET_KEY,
)

from app.models import Post, ViewCountBatch


logger = logging.getLogger(__name__)


MOVE_BATCH_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end

redis.call('RENAME', KEYS[1], KEYS[2])
redis.call('SADD', KEYS[3], ARGV[1])

return 1
"""


RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end

return 0
"""


def create_batch(client):

    batch_id = str(uuid.uuid4())

    batch_key = f"superiornews:view_batch:{batch_id}"

    result = client.eval(
        MOVE_BATCH_SCRIPT,
        3,
        PENDING_VIEWS_KEY,
        batch_key,
        BATCH_SET_KEY,
        batch_id,
    )

    return batch_id if result else None


def process_batch(client, batch_id):

    batch_key = f"superiornews:view_batch:{batch_id}"

    views = client.hgetall(batch_key)

    if not views:

        client.delete(batch_key)
        client.srem(BATCH_SET_KEY, batch_id)

        return True

    try:

        existing = ViewCountBatch.query.filter_by(
            batch_id=batch_id
        ).first()

        if not existing:

            for post_id, count in views.items():

                post_id = int(post_id)
                count = int(count)

                if count <= 0:
                    continue

                db.session.query(Post).filter(
                    Post.id == post_id
                ).update(
                    {
                        Post.views: (
                            db.func.coalesce(Post.views, 0)
                            + count
                        )
                    },
                    synchronize_session=False,
                )

            db.session.add(
                ViewCountBatch(
                    batch_id=batch_id,
                    processed_at=datetime.now(UTC),
                )
            )

            db.session.commit()

            logger.info(
                "Committed view batch %s: %s articles",
                batch_id,
                len(views),
            )

        else:

            logger.info(
                "Batch %s was already committed.",
                batch_id,
            )

        # Only delete Redis data after successful DB commit
        # or confirmation that the batch was already committed.

        for post_id in views:

            cache.delete(
                f"post_views:{post_id}"
            )

        client.delete(batch_key)
        client.srem(BATCH_SET_KEY, batch_id)

        return True

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed processing view batch %s",
            batch_id,
        )

        return False

    finally:

        db.session.remove()


def flush_views():

    client = get_redis_client()

    lock_key = "superiornews:view_flush_lock"

    lock_token = str(uuid.uuid4())

    lock_acquired = client.set(
        lock_key,
        lock_token,
        nx=True,
        ex=240,
    )

    if not lock_acquired:

        logger.info("Another view flush is running.")

        return {
            "status": "already_running",
            "processed": 0,
            "failed": 0,
        }

    processed = 0
    failed = 0

    try:

        # Recover unfinished batches first.

        batch_ids = client.smembers(
            BATCH_SET_KEY
        )

        # Move new pending views into a separate batch.

        new_batch_id = create_batch(client)

        if new_batch_id:
            batch_ids.add(new_batch_id)

        for batch_id in batch_ids:

            if process_batch(client, batch_id):
                processed += 1
            else:
                failed += 1

        return {
            "status": "completed",
            "processed": processed,
            "failed": failed,
        }

    finally:

        # Never delete another execution's lock.

        client.eval(
            RELEASE_LOCK_SCRIPT,
            1,
            lock_key,
            lock_token,
        )