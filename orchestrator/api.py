"""
FastAPI REST service for CardataScraper.
Manages data sources (web_sources) and triggers scraping via the orchestrator.
"""

import datetime
import json
import os
import re
import sys
import time
from typing import Any, Optional

import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv

# Add orchestrator directory to path for standalone runs (outside Docker package context)
sys.path.insert(0, os.path.dirname(__file__))

try:
    # When run as part of the orchestrator package (Docker: uvicorn orchestrator.api:app)
    from .orchestrator import Orchestrator, resolve_env_vars
    from . import db
    from . import cloud_db
except ImportError:
    # When run standalone (local dev: python api.py)
    from orchestrator import Orchestrator, resolve_env_vars
    import db
    import cloud_db


# ============================================================
# Pydantic models
# ============================================================

class SourceCreate(BaseModel):
    url: str
    title: Optional[str] = None


class SourceUpdate(BaseModel):
    title: Optional[str] = None
    status: Optional[str] = None
    scrape_interval: Optional[int] = None


# ============================================================
# App setup
# ============================================================

app = FastAPI(title="CardataScraper API", version="1.0.0")


class DateTimeEncoder(json.JSONEncoder):
    """Custom JSON encoder that handles datetime objects."""
    def default(self, obj):
        if isinstance(obj, (datetime.datetime, datetime.date)):
            return obj.isoformat()
        if isinstance(obj, datetime.timedelta):
            return str(obj)
        return super().default(obj)

# Load configuration and resolve environment variables
load_dotenv()
config_path = os.path.join(os.path.dirname(__file__), "../config/settings.yaml")
with open(config_path, 'r') as f:
    config = resolve_env_vars(yaml.safe_load(f))

# Initialize DB connection pool
db.init_pool(db.get_dsn(config))

# Initialize Neon cloud DB connection pool if configured
cloud_dsn = cloud_db.get_cloud_dsn(config)
if cloud_dsn:
    try:
        cloud_db.init_cloud_pool(cloud_dsn)
        print("[API] Cloud database (Neon) pool initialized.")
    except Exception as e:
        print(f"[API] Warning: Failed to initialize cloud database: {e}")
else:
    print("[API] Cloud database (Neon) not configured. Set NEON_* env vars to enable.")

# Initialize orchestrator (shared instance)
orchestrator = Orchestrator(config_path)


@app.on_event("startup")
async def startup_event():
    """Start the orchestrator on API startup."""
    import threading
    orchestrator_thread = threading.Thread(target=orchestrator.start, daemon=True)
    orchestrator_thread.start()


@app.on_event("shutdown")
async def shutdown_event():
    """Stop the orchestrator and close DB pools on shutdown."""
    orchestrator.stop()
    db.close_pool()
    cloud_db.close_cloud_pool()


# ============================================================
# Source endpoints
# ============================================================

@app.get("/sources")
def list_sources(
    status: Optional[str] = Query(None, description="Filter by status"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List data sources with optional status filter."""
    try:
        sources = db.get_sources(status=status, limit=limit, offset=offset)
        return {"sources": sources, "total": len(sources)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/sources", status_code=201)
def create_source(source: SourceCreate):
    """Add a new data source."""
    try:
        source_id = db.insert_source(url=source.url, title=source.title)
        return {"id": source_id, "url": source.url, "title": source.title}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/sources/{source_id}")
def get_source(source_id: int):
    """Get a single source by ID."""
    source = db.get_source_by_id(source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    return source


@app.put("/sources/{source_id}")
def update_source(source_id: int, source: SourceUpdate):
    """Update a source (status, interval, title)."""
    existing = db.get_source_by_id(source_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Source not found")

    try:
        updated = db.update_source(
            source_id=source_id,
            title=source.title,
            status=source.status,
            scrape_interval=source.scrape_interval,
        )
        if not updated:
            raise HTTPException(status_code=500, detail="Failed to update source")
        return {"id": source_id, "status": "updated"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/sources/{source_id}")
def delete_source(source_id: int):
    """Delete a source."""
    existing = db.get_source_by_id(source_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Source not found")

    try:
        deleted = db.delete_source(source_id)
        if not deleted:
            raise HTTPException(status_code=500, detail="Failed to delete source")
        return {"id": source_id, "status": "deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Source posts
# ============================================================

@app.get("/sources/{source_id}/posts")
def get_source_posts(
    source_id: int,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get posts for a specific source."""
    existing = db.get_source_by_id(source_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Source not found")

    try:
        posts = db.get_source_posts(source_id=source_id, limit=limit, offset=offset)
        return {"posts": posts, "total": len(posts)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Scraping triggers
# ============================================================

@app.post("/sources/{source_id}/scrape")
def scrape_source(source_id: int):
    """Trigger scraping of one source."""
    source = db.get_source_by_id(source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    if source.get('status') == 'blocked':
        raise HTTPException(status_code=400, detail="Source is blocked")

    try:
        result = orchestrator.submit_urls([source['url']])
        return {
            "source_id": source_id,
            "url": source['url'],
            "submitted": result.get('created', 0),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/sources/scrape-all")
def scrape_all_sources():
    """Trigger scraping of all active sources."""
    try:
        sources = db.get_sources(status='active')
        urls = [s['url'] for s in sources]
        if not urls:
            return {"message": "No active sources", "submitted": 0}

        result = orchestrator.submit_urls(urls)
        return {
            "total_sources": len(sources),
            "submitted": result.get('created', 0),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/sources/scrape-next")
def scrape_next_source(count: int = Query(1, ge=1, le=50, description="Number of sources to cycle through")):
    """
    Submit the least recently scraped active sources for scraping.
    Prioritizes sources that have not been scraped or were scraped longest ago.
    """
    try:
        sources = db.get_sources(status='active')
        if not sources:
            return {"message": "No active sources", "submitted": 0}

        # Get last scraped times from Redis
        urls = [s['url'] for s in sources]
        last_scraped = orchestrator.task_manager.get_urls_last_scraped(urls)

        # Build (last_scraped_time, source) tuples; never scraped = 0 (highest priority)
        source_times = []
        for s in sources:
            ts = last_scraped.get(s['url'])
            if ts is None:
                ts = 0
            source_times.append((ts, s))

        # Sort by last scraped time ascending (least recent first)
        source_times.sort(key=lambda x: x[0])

        # Pick the batch of least recently scraped sources
        batch = source_times[:count]
        submitted = []

        for ts, source in batch:
            result = orchestrator.submit_urls([source['url']])
            now = time.time()
            age_seconds = int(now - ts) if ts > 0 else None
            submitted.append({
                "source_id": source.get('id_web_src'),
                "url": source['url'],
                "submitted": result.get('created', 0),
                "last_scraped_seconds_ago": age_seconds,
            })

        return {
            "total_sources": len(sources),
            "requested": count,
            "submitted": len(submitted),
            "sources": submitted,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Metrics
# ============================================================

@app.get("/metrics")
def get_metrics(
    source_id: Optional[int] = Query(None, description="Filter by source ID"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get scraping metrics."""
    try:
        metrics = db.get_metrics(source_id=source_id, limit=limit, offset=offset)
        return {"metrics": metrics, "total": len(metrics)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Cookie management endpoints
# ============================================================

# Redis cookie keys
COOKIE_STORAGE_KEY = "facebook:cookies:storage-state"
COOKIE_TIMESTAMP_KEY = "facebook:cookies:updated_at"
COOKIE_REFRESH_QUEUE = "cookie_refresh_requests"


def _get_redis_client():
    """Get a Redis client from config."""
    import redis
    redis_config = config.get('redis', {})
    return redis.Redis(
        host=redis_config.get('host', 'localhost'),
        port=redis_config.get('port', 6379),
        password=redis_config.get('password') or None,
        decode_responses=True,
    )


@app.get("/cookies/status")
def cookies_status():
    """
    Get the current status of shared Facebook cookies.
    Returns cookie age, last update time, and whether a refresh is pending.
    """
    try:
        r = _get_redis_client()
        has_cookies = r.exists(COOKIE_STORAGE_KEY) == 1
        updated_at_raw = r.get(COOKIE_TIMESTAMP_KEY)
        refresh_pending = r.llen(COOKIE_REFRESH_QUEUE) > 0

        now = int(datetime.datetime.now().timestamp())
        age_seconds = 0
        updated_at = None

        if updated_at_raw:
            updated_at = int(updated_at_raw)
            age_seconds = now - updated_at

        return {
            "hasCookies": bool(has_cookies),
            "updatedAt": updated_at,
            "ageSeconds": age_seconds,
            "refreshPending": bool(refresh_pending),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/cookies/refresh")
def cookies_force_refresh():
    """
    Force a cookie refresh by pushing a request to the refresh queue.
    One worker will pick it up and perform the login.
    """
    try:
        r = _get_redis_client()
        r.rpush(COOKIE_REFRESH_QUEUE, json.dumps({
            "workerId": "orchestrator-api",
            "timestamp": int(datetime.datetime.now().timestamp() * 1000),
        }))
        return {
            "submitted": True,
            "message": "Cookie refresh request submitted. A worker will handle it.",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Queue status
# ============================================================

@app.get("/queue/status")
def queue_status():
    """
    Get the current status of all Redis task queues.
    Returns the number of pending scrape tasks, results, errors,
    and process tasks/results.
    """
    try:
        r = _get_redis_client()
        pending_tasks = r.llen("scrape_tasks")
        pending_results = r.llen("scrape_results")
        pending_errors = r.llen("scrape_errors")
        pending_refresh = r.llen(COOKIE_REFRESH_QUEUE)
        pending_process_tasks = r.llen(orchestrator.process_tasks_key)
        active_process_tasks = r.llen(orchestrator.process_active_key)
        pending_process_results = r.llen(orchestrator.process_results_key)
        return {
            "pendingTasks": pending_tasks,
            "pendingResults": pending_results,
            "pendingErrors": pending_errors,
            "pendingCookieRefresh": pending_refresh,
            "pendingProcessTasks": pending_process_tasks,
            "activeProcessTasks": active_process_tasks,
            "pendingProcessResults": pending_process_results,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Batch processing endpoints
# ============================================================

@app.post("/process/batch")
def process_batch():
    """
    Queue the next worker-sized batch when processor capacity allows it.
    """
    try:
        result = orchestrator._queue_pending_raw_posts()
        result['message'] = (
            f"Queue attempt failed: {result['error']}"
            if result.get('error')
            else f"Queued {result['queued']} posts"
            if result['queued']
            else (
                f"No batch queued: {result['simultaneous_tasks']} tasks are queued or active; "
                "the concurrency threshold has not been reached or no raw posts remain"
            )
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/process/status")
def process_status():
    """
    Get the current processing status: post counts by status,
    pending tasks in the queue, and recent processor metrics.
    """
    try:
        counts = db.count_posts_by_status()
        total_posts = sum(counts.values())

        # Queue depth
        pending_in_queue = orchestrator.redis.llen(orchestrator.process_tasks_key)
        active_in_redis = orchestrator.redis.llen(orchestrator.process_active_key)
        pending_results = orchestrator.redis.llen(orchestrator.process_results_key)

        # Recent processor metrics
        processor_metrics = db.get_processor_metrics(limit=10)

        return {
            "total_posts": total_posts,
            "by_status": counts,
            "processing": {
                "workers": orchestrator.processor_worker_count,
                "batch_size": orchestrator.processor_worker_count,
                "max_simultaneous_tasks": max(
                    1, orchestrator.processor_worker_count * 2 - 1
                ),
                "active_tasks": pending_in_queue + active_in_redis,
            },
            "queue": {
                "pending_tasks": pending_in_queue,
                "active_tasks": active_in_redis,
                "pending_results": pending_results,
            },
            "recent_batches": processor_metrics,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/process/metrics")
def get_processor_metrics(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get processor batch metrics."""
    try:
        metrics = db.get_processor_metrics(limit=limit, offset=offset)
        return {"metrics": metrics, "total": len(metrics)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# Health check
# ============================================================

@app.get("/health")
def health_check():
    """Health check endpoint."""
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
