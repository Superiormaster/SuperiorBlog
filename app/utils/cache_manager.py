import os
import logging
import hashlib
import time
import uuid

from datetime import datetime, UTC
from flask import session, has_request_context

from app.extensions import cache


logger = logging.getLogger(__name__)


# =========================================================
# CACHE CONFIGURATION
# =========================================================

CACHE_TTL = 60 * 60 * 24  # 24 hours

LAST_SEEN_INTERVAL = 15 * 60

PAGE_VIEW_TTL = 60 * 60 * 24


# =========================================================
# CACHE INITIALIZATION
# =========================================================

def init_cache(app):

    redis_url = (
        os.getenv("REDIS_URL")
        or app.config.get("REDIS_URL")
    )

    cache_config = {
        "CACHE_DEFAULT_TIMEOUT": CACHE_TTL,
        "CACHE_KEY_PREFIX": "superiornews:",
    }

    if redis_url:

        cache_config.update({
            "CACHE_TYPE": "RedisCache",
            "CACHE_REDIS_URL": redis_url,
            "CACHE_OPTIONS": {
                "socket_connect_timeout": 5,
                "socket_timeout": 5,
                "retry_on_timeout": True,
                "health_check_interval": 30,
            },
        })

        logger.info(
            "Redis cache configured for SuperiorNews."
        )

    else:

        cache_config.update({
            "CACHE_TYPE": "SimpleCache",
            "CACHE_THRESHOLD": 500,
        })

        logger.warning(
            "REDIS_URL is not configured. "
            "Using process-local SimpleCache."
        )

    app.config.update(cache_config)

    try:

        cache.init_app(app)

    except Exception:

        logger.exception(
            "Cache initialization failed."
        )

        app.config.update({
            "CACHE_TYPE": "SimpleCache",
            "CACHE_DEFAULT_TIMEOUT": CACHE_TTL,
            "CACHE_THRESHOLD": 500,
            "CACHE_KEY_PREFIX": "superiornews:",
        })

        cache.init_app(app)


# =========================================================
# SAFE CACHE OPERATIONS
# =========================================================

def get_cached_value(
    key,
    timeout=CACHE_TTL,
    loader=None,
):

    if loader is None:
        raise ValueError(
            "A loader function is required."
        )

    try:

        value = cache.get(key)

        if value is not None:
            return value

    except Exception:

        logger.exception(
            "Cache read failed: %s",
            key,
        )

    value = loader()

    try:

        cache.set(
            key,
            value,
            timeout=timeout,
        )

    except Exception:

        logger.exception(
            "Cache write failed: %s",
            key,
        )

    return value


def delete_cache(key):

    try:
        cache.delete(key)

    except Exception:

        logger.exception(
            "Cache deletion failed: %s",
            key,
        )


def delete_cache_many(*keys):

    try:

        cache.delete_many(*keys)

    except Exception:

        for key in keys:
            delete_cache(key)


# =========================================================
# VERSIONED CACHE
# =========================================================

def get_cache_version(prefix):

    version_key = f"cache_version:{prefix}"

    try:

        version = cache.get(version_key)

        if version is not None:
            return version

        # Initialize version safely.
        initial_version = uuid.uuid4().hex

        cache.add(
            version_key,
            initial_version,
            timeout=0,
        )

        version = cache.get(version_key)

        return version or initial_version

    except Exception:

        logger.exception(
            "Cache version read failed: %s",
            prefix,
        )

        return "uncached"


def bump_cache_version(prefix):

    version_key = f"cache_version:{prefix}"

    try:

        new_version = uuid.uuid4().hex

        cache.set(
            version_key,
            new_version,
            timeout=0,
        )

        logger.debug(
            "Cache version updated: %s",
            prefix,
        )

        return new_version

    except Exception:

        logger.exception(
            "Cache version update failed: %s",
            prefix,
        )

        return None


def versioned_cache_key(prefix, *parts):

    version = get_cache_version(prefix)

    suffix = ":".join(
        str(part)
        for part in parts
    )

    return (
        f"{prefix}:v{version}:{suffix}"
    )


# =========================================================
# LAST SEEN THROTTLING
# =========================================================

def should_update_last_seen():

    if not has_request_context():
        return False

    now = int(time.time())

    try:

        last_update = int(
            session.get(
                "_last_seen_update",
                0,
            ) or 0
        )

    except (TypeError, ValueError):

        last_update = 0

    if now - last_update < LAST_SEEN_INTERVAL:
        return False

    session["_last_seen_update"] = now
    session.modified = True

    return True


# =========================================================
# PAGE VIEW DEDUPLICATION
# =========================================================

def should_record_page_view(
    session_id,
    path,
    ttl=PAGE_VIEW_TTL,
):

    if not session_id or not path:
        return True

    raw_key = f"{session_id}:{path}"

    hashed_key = hashlib.sha256(
        raw_key.encode("utf-8")
    ).hexdigest()

    cache_key = f"page_view:{hashed_key}"

    try:

        return cache.add(
            cache_key,
            True,
            timeout=ttl,
        )

    except Exception:

        logger.exception(
            "Page-view cache deduplication failed."
        )

    if not has_request_context():
        return True

    try:

        now = int(time.time())

        recorded_views = session.get(
            "_page_view_fallback",
            {},
        )

        if not isinstance(recorded_views, dict):
            recorded_views = {}

        recorded_views = {
            key: timestamp
            for key, timestamp in recorded_views.items()
            if isinstance(timestamp, int)
            and now - timestamp < ttl
        }

        if hashed_key in recorded_views:
            return False

        recorded_views[hashed_key] = now

        if len(recorded_views) > 50:

            recorded_views = dict(
                sorted(
                    recorded_views.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )[:50]
            )

        session["_page_view_fallback"] = recorded_views
        session.modified = True

        return True

    except Exception:

        logger.exception(
            "Page-view fallback failed."
        )

        return True


# =========================================================
# GLOBAL NAVIGATION CACHE
# =========================================================

def get_nav_categories(loader):

    return get_cached_value(
        versioned_cache_key(
            "global_navigation",
            "categories",
        ),
        timeout=CACHE_TTL,
        loader=loader,
    )


def get_breaking_post(loader):

    return get_cached_value(
        versioned_cache_key(
            "global_navigation",
            "breaking",
        ),
        timeout=300,
        loader=loader,
    )


def invalidate_global_navigation():

    bump_cache_version(
        "global_navigation"
    )


# =========================================================
# HOMEPAGE CACHE
# =========================================================

def invalidate_homepage_cache():

    bump_cache_version(
        "homepage"
    )


# =========================================================
# CATEGORY CACHE
# =========================================================

def invalidate_category_cache(category_id=None):

    bump_cache_version(
        "category"
    )

    if category_id is not None:

        delete_cache(
            f"public_category_trending_ids_{category_id}"
        )


# =========================================================
# POST CACHE
# =========================================================

def invalidate_post_cache(post_slug=None):

    bump_cache_version(
        "post"
    )

    if post_slug:

        delete_cache(
            f"public_post_{post_slug}"
        )

        delete_cache(
            f"post_detail_{post_slug}"
        )


# =========================================================
# USER DASHBOARD CACHE
# =========================================================

def invalidate_user_dashboard(user_id):

    if user_id is None:
        return

    bump_cache_version(
        f"user_dashboard:{user_id}"
    )


# =========================================================
# ADMIN DASHBOARD CACHE
# =========================================================

def invalidate_admin_dashboard():

    bump_cache_version(
        "admin_dashboard"
    )


# =========================================================
# PUBLIC CONTENT INVALIDATION
# =========================================================

def clear_public_content_cache():

    invalidate_homepage_cache()

    invalidate_global_navigation()


def invalidate_all_post_caches(
    post_slug=None,
    category_id=None,
    user_id=None,
):

    invalidate_post_cache(post_slug)

    invalidate_category_cache(category_id)

    invalidate_homepage_cache()

    invalidate_global_navigation()

    if user_id is not None:

        invalidate_user_dashboard(user_id)

    invalidate_admin_dashboard()


def should_check_daily_tokens(user_id):
    """
    Returns True only the first time a user is checked each day.
    Uses Redis through the existing Flask cache.
    """

    today = datetime.now(UTC).date().isoformat()

    key = f"daily_token_check:{user_id}:{today}"

    try:
        # Atomic: only one request per user per day gets True.
        return cache.add(
            key,
            True,
            timeout=60 * 60 * 48,
        )

    except Exception:
        logger.exception(
            "Daily token check cache failed for user %s",
            user_id,
        )

        # Fail safely: check the database.
        return True