"""Helpers for keeping processor work within the configured concurrency limit."""

import json
import logging

try:
    from .queue_limits import get_next_batch_size, get_queue_limits
except ImportError:
    from queue_limits import get_next_batch_size, get_queue_limits


logger = logging.getLogger(__name__)


def _load_db():
    try:
        from . import db
    except ImportError:
        import db
    return db


def enqueue_next_batch(
    redis_client,
    queue_key,
    worker_count,
    db_module=None,
    active_queue_key=None,
):
    batch_size, max_simultaneous_tasks = get_queue_limits(worker_count)
    database = db_module or _load_db()
    active_queue_key = active_queue_key or f"{queue_key}:active"
    lock = redis_client.lock(
        f"{queue_key}:enqueue_lock",
        timeout=30,
        blocking_timeout=5,
    )
    if not lock.acquire(blocking=True):
        raise TimeoutError("Could not acquire the processor queue lock")

    post_ids = []
    try:
        queued_tasks = redis_client.llen(queue_key)
        active_tasks = redis_client.llen(active_queue_key)
        simultaneous_tasks = queued_tasks + active_tasks
        next_batch_size = get_next_batch_size(worker_count, simultaneous_tasks)
        if next_batch_size == 0:
            return {
                "queued": 0,
                "post_ids": [],
                "batch_size": batch_size,
                "max_simultaneous_tasks": max_simultaneous_tasks,
                "queued_tasks": queued_tasks,
                "active_tasks": active_tasks,
                "simultaneous_tasks": simultaneous_tasks,
            }

        posts = database.claim_raw_posts_for_processing(next_batch_size)
        if not posts:
            return {
                "queued": 0,
                "post_ids": [],
                "batch_size": batch_size,
                "max_simultaneous_tasks": max_simultaneous_tasks,
                "queued_tasks": queued_tasks,
                "active_tasks": active_tasks,
                "simultaneous_tasks": simultaneous_tasks,
            }

        post_ids = [post["id_raw_post"] for post in posts]
        pipeline = redis_client.pipeline(transaction=True)
        for post in posts:
            task = {
                "id_raw_post": post["id_raw_post"],
                "source_url": post.get("source_url") or "",
                "post_text": None,
            }
            pipeline.rpush(queue_key, json.dumps(task))
        pipeline.execute()
    except Exception:
        if post_ids:
            try:
                database.update_post_process_status_batch(post_ids, "raw")
            except Exception:
                logger.exception("Failed to release claimed posts after Redis enqueue failure")
        raise
    finally:
        lock.release()

    queued_tasks = redis_client.llen(queue_key)
    active_tasks = redis_client.llen(active_queue_key)
    return {
        "queued": len(post_ids),
        "post_ids": post_ids,
        "batch_size": batch_size,
        "max_simultaneous_tasks": max_simultaneous_tasks,
        "queued_tasks": queued_tasks,
        "active_tasks": active_tasks,
        "simultaneous_tasks": queued_tasks + active_tasks,
    }