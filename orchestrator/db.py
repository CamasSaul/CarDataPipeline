"""
PostgreSQL database connection pool and helper functions for CardataScraper.
"""

import json
import time
from typing import List, Dict, Any, Optional
from contextlib import contextmanager

import psycopg2
from psycopg2 import pool
from psycopg2.extras import execute_values, RealDictCursor

# Global connection pool (initialized once)
_conn_pool: Optional[pool.ThreadedConnectionPool] = None


def init_pool(dsn: str, min_conn: int = 2, max_conn: int = 10) -> None:
    """
    Initialize the connection pool.

    Args:
        dsn: PostgreSQL connection string
        min_conn: Minimum number of connections
        max_conn: Maximum number of connections
    """
    global _conn_pool
    if _conn_pool is None:
        _conn_pool = pool.ThreadedConnectionPool(min_conn, max_conn, dsn)


def get_dsn(config: Dict[str, Any]) -> str:
    """
    Build a PostgreSQL DSN from config dict.

    Args:
        config: Dict with 'postgres' section from settings.yaml

    Returns:
        PostgreSQL connection string
    """
    pg = config.get('postgres', {})
    return (
        f"host={pg.get('host', 'localhost')} "
        f"port={pg.get('port', 5432)} "
        f"dbname={pg.get('database', 'cardata')} "
        f"user={pg.get('user', 'cardata_user')} "
        f"password={pg.get('password', 'cardata_password')}"
    )


@contextmanager
def get_connection():
    """Context manager for getting a connection from the pool."""
    if _conn_pool is None:
        raise RuntimeError("Connection pool not initialized. Call init_pool() first.")
    conn = _conn_pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _conn_pool.putconn(conn)


# ============================================================
# Web Sources
# ============================================================

def get_sources(
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0
) -> List[Dict[str, Any]]:
    """
    List web sources with optional status filter.

    Args:
        status: Filter by status ('active', 'paused', 'blocked')
        limit: Maximum number of sources to return
        offset: Number of sources to skip

    Returns:
        List of source dicts
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if status:
                cur.execute(
                    "SELECT id_web_src, url, title, last_scraped_at, status, scrape_interval "
                    "FROM web_sources WHERE status = %s ORDER BY id_web_src LIMIT %s OFFSET %s",
                    (status, limit, offset),
                )
            else:
                cur.execute(
                    "SELECT id_web_src, url, title, last_scraped_at, status, scrape_interval "
                    "FROM web_sources ORDER BY id_web_src LIMIT %s OFFSET %s",
                    (limit, offset),
                )
            return list(cur.fetchall())


def get_source_by_id(source_id: int) -> Optional[Dict[str, Any]]:
    """Get a single source by ID."""
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id_web_src, url, title, last_scraped_at, status, scrape_interval "
                "FROM web_sources WHERE id_web_src = %s",
                (source_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def get_source_by_url(url: str) -> Optional[Dict[str, Any]]:
    """Get a source by URL."""
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id_web_src, url, title, last_scraped_at, status, scrape_interval "
                "FROM web_sources WHERE url = %s",
                (url,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def insert_source(url: str, title: Optional[str] = None) -> int:
    """
    Insert a new source.

    Args:
        url: Source URL
        title: Optional source title

    Returns:
        The new source ID
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO web_sources (url, title) VALUES (%s, %s) RETURNING id_web_src",
                (url, title),
            )
            return cur.fetchone()[0]


def update_source(
    source_id: int,
    title: Optional[str] = None,
    status: Optional[str] = None,
    scrape_interval: Optional[int] = None,
) -> bool:
    """
    Update a source.

    Args:
        source_id: Source ID
        title: New title
        status: New status ('active', 'paused', 'blocked')
        scrape_interval: New scrape interval in seconds

    Returns:
        True if a row was updated
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            updates = []
            values = []
            if title is not None:
                updates.append("title = %s")
                values.append(title)
            if status is not None:
                updates.append("status = %s")
                values.append(status)
            if scrape_interval is not None:
                updates.append("scrape_interval = %s")
                values.append(scrape_interval)
            if not updates:
                return False
            values.append(source_id)
            cur.execute(
                f"UPDATE web_sources SET {', '.join(updates)} WHERE id_web_src = %s",
                values,
            )
            return cur.rowcount > 0


def delete_source(source_id: int) -> bool:
    """
    Delete a source.

    Args:
        source_id: Source ID

    Returns:
        True if a row was deleted
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM web_sources WHERE id_web_src = %s", (source_id,))
            return cur.rowcount > 0


def update_source_last_scraped(source_id: int) -> None:
    """Update the last_scraped_at timestamp for a source."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE web_sources SET last_scraped_at = NOW() WHERE id_web_src = %s",
                (source_id,),
            )


# ============================================================
# Raw Posts
# ============================================================

def insert_posts(
    source_id: int, posts: List[Dict[str, Any]]
) -> int:
    """
    Insert posts into raw_posts with deduplication.

    Uses INSERT ... ON CONFLICT DO NOTHING to skip duplicates.

    Args:
        source_id: Web source ID (foreign key to web_sources)
        posts: List of dicts with 'text' and 'contentHash'

    Returns:
        Number of new rows inserted
    """
    if not posts:
        return 0

    values = [
        (source_id, p['text'], p['contentHash'])
        for p in posts
    ]

    with get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO raw_posts (id_web_source, raw_text, hash)
                VALUES %s
                ON CONFLICT (hash) DO NOTHING
                """,
                values,
                page_size=100,
            )
            return cur.rowcount


# ============================================================
# Metrics
# ============================================================

def insert_metrics(
    id_web_source: int,
    task_id: str,
    worker_id: str,
    process_status: str,
    scraping_time_seconds: float,
    db_insert_time_seconds: float,
    scraped_posts_count: int,
    new_rows_count: int,
    invalid_rows_count: int,
    duplicated_rows_count: int,
    error_message: Optional[str] = None,
) -> int:
    """
    Insert a complete metrics_scraper row.

    The orchestrator is the sole writer of this table.

    Args:
        id_web_source: Reference to the source that was scraped
        task_id: The Redis task ID
        worker_id: The worker that performed the scrape
        process_status: 'success', 'partial', or 'failed'
        scraping_time_seconds: Worker scrape time
        db_insert_time_seconds: DB insert time
        scraped_posts_count: Total valid posts from worker
        new_rows_count: Posts inserted into raw_posts
        invalid_rows_count: Posts filtered by driver
        duplicated_rows_count: Posts rejected by DB (hash already existed)
        error_message: Error message on failure, NULL otherwise

    Returns:
        The new metric row ID
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO metrics_scraper (
                    id_web_source, task_id, worker_id, process_status,
                    scraping_time_seconds, db_insert_time_seconds,
                    scraped_posts_count, new_rows_count, invalid_rows_count,
                    duplicated_rows_count, error_message
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id_metric_scraper
                """,
                (
                    id_web_source,
                    task_id,
                    worker_id,
                    process_status,
                    scraping_time_seconds,
                    db_insert_time_seconds,
                    scraped_posts_count,
                    new_rows_count,
                    invalid_rows_count,
                    duplicated_rows_count,
                    error_message,
                ),
            )
            return cur.fetchone()[0]


def get_metrics(
    source_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """
    Query scraping metrics.

    Args:
        source_id: Filter by source ID
        limit: Maximum number of metrics to return
        offset: Number of metrics to skip

    Returns:
        List of metric dicts
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if source_id:
                cur.execute(
                    """
                    SELECT id_metric_scraper, created_at, id_web_source, task_id,
                           worker_id, process_status, scraping_time_seconds,
                           db_insert_time_seconds, scraped_posts_count,
                           new_rows_count, invalid_rows_count,
                           duplicated_rows_count, error_message
                    FROM metrics_scraper
                    WHERE id_web_source = %s
                    ORDER BY created_at DESC LIMIT %s OFFSET %s
                    """,
                    (source_id, limit, offset),
                )
            else:
                cur.execute(
                    """
                    SELECT id_metric_scraper, created_at, id_web_source, task_id,
                           worker_id, process_status, scraping_time_seconds,
                           db_insert_time_seconds, scraped_posts_count,
                           new_rows_count, invalid_rows_count,
                           duplicated_rows_count, error_message
                    FROM metrics_scraper
                    ORDER BY created_at DESC LIMIT %s OFFSET %s
                    """,
                    (limit, offset),
                )
            return [dict(row) for row in cur.fetchall()]


# ============================================================
# Source Posts
# ============================================================

def get_post_by_id(post_id: int) -> Optional[Dict[str, Any]]:
    """
    Get a single post by ID.

    Args:
        post_id: Raw post ID

    Returns:
        Post dict or None
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id_raw_post, id_web_source, raw_text, hash,
                       scraped_at, process_status, invalid_count, last_processed_at
                FROM raw_posts
                WHERE id_raw_post = %s
                """,
                (post_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def update_post_process_status(post_id: int, status: str) -> bool:
    """
    Update the process_status of a raw post.

    Args:
        post_id: Raw post ID
        status: New status ('raw', 'invalid', 'error', 'processed')

    Returns:
        True if a row was updated
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE raw_posts SET process_status = %s, last_processed_at = NOW() WHERE id_raw_post = %s",
                (status, post_id),
            )
            return cur.rowcount > 0


def get_source_posts(
    source_id: int,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """
    Get posts for a specific source.

    Args:
        source_id: Source ID
        limit: Maximum number of posts
        offset: Number of posts to skip

    Returns:
        List of post dicts
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id_raw_post, id_web_source, raw_text, hash,
                       scraped_at, process_status, invalid_count, last_processed_at
                FROM raw_posts
                WHERE id_web_source = %s
                ORDER BY scraped_at DESC LIMIT %s OFFSET %s
                """,
                (source_id, limit, offset),
            )
            return [dict(row) for row in cur.fetchall()]


def get_unprocessed_posts(
    limit: int = 10,
    process_status: str = 'raw',
) -> List[Dict[str, Any]]:
    """
    Get posts that have not been processed yet, ordered by oldest first.

    Args:
        limit: Maximum number of posts to return
        process_status: Filter by process_status (default 'raw')

    Returns:
        List of post dicts with id_raw_post, id_web_source, hash
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id_raw_post, id_web_source, hash, scraped_at
                FROM raw_posts
                WHERE process_status = %s
                ORDER BY id_raw_post ASC
                LIMIT %s
                """,
                (process_status, limit),
            )
            return [dict(row) for row in cur.fetchall()]


def claim_raw_posts_for_processing(batch_size: int = 1) -> List[Dict[str, Any]]:
    """Atomically reserve the next eligible raw posts in ascending ID order."""
    batch_size = max(1, int(batch_size))
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (6148330104,))
            cur.execute(
                """
                WITH candidates AS (
                    SELECT id_raw_post
                    FROM raw_posts
                    WHERE process_status = 'raw'
                    ORDER BY id_raw_post ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                ), claimed AS (
                    UPDATE raw_posts AS rp
                    SET process_status = 'pending'
                    FROM candidates
                    WHERE rp.id_raw_post = candidates.id_raw_post
                    RETURNING rp.id_raw_post, rp.id_web_source
                )
                SELECT claimed.id_raw_post, ws.url AS source_url
                FROM claimed
                LEFT JOIN web_sources AS ws
                    ON ws.id_web_src = claimed.id_web_source
                ORDER BY claimed.id_raw_post ASC
                """,
                (batch_size,),
            )
            return [dict(row) for row in cur.fetchall()]


def count_posts_by_status() -> Dict[str, int]:
    """
    Count raw_posts grouped by process_status.

    Returns:
        Dict mapping process_status to count
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT process_status, COUNT(*) AS count
                FROM raw_posts
                GROUP BY process_status
                ORDER BY process_status
                """
            )
            rows = cur.fetchall()
            return {row['process_status']: row['count'] for row in rows}


def update_post_process_status_batch(
    post_ids: List[int], status: str
) -> int:
    """
    Update the process_status of multiple raw posts at once.

    Args:
        post_ids: List of raw post IDs
        status: New status ('raw', 'invalid', 'error', 'processed', 'pending')

    Returns:
        Number of rows updated
    """
    if not post_ids:
        return 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE raw_posts SET process_status = %s, last_processed_at = NOW() "
                "WHERE id_raw_post = ANY(%s)",
                (status, post_ids),
            )
            return cur.rowcount


def insert_processor_metrics(
    batch_id: str,
    posts_queued: int,
    posts_processed: int,
    posts_failed: int,
    posts_no_car: int,
    processing_time_seconds: float,
    error_message: Optional[str] = None,
) -> int:
    """
    Insert a metrics_processor row for a batch processing run.

    Args:
        batch_id: Unique batch identifier
        posts_queued: Number of posts queued in this batch
        posts_processed: Number of posts successfully processed
        posts_failed: Number of posts that failed processing
        posts_no_car: Number of posts where no car data was found
        processing_time_seconds: Total processing time for the batch
        error_message: Error message on failure, NULL otherwise

    Returns:
        The new metric row ID
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO metrics_processor (
                    batch_id, posts_queued, posts_processed, posts_failed,
                    posts_no_car, processing_time_seconds, error_message
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id_metric_processor
                """,
                (
                    batch_id,
                    posts_queued,
                    posts_processed,
                    posts_failed,
                    posts_no_car,
                    round(processing_time_seconds, 4),
                    error_message,
                ),
            )
            return cur.fetchone()[0]


def get_processor_metrics(
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """
    Query processor metrics.

    Args:
        limit: Maximum number of metrics to return
        offset: Number of metrics to skip

    Returns:
        List of metric dicts
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id_metric_processor, created_at, batch_id,
                       posts_queued, posts_processed, posts_failed,
                       posts_no_car, processing_time_seconds, error_message
                FROM metrics_processor
                ORDER BY created_at DESC LIMIT %s OFFSET %s
                """,
                (limit, offset),
            )
            return [dict(row) for row in cur.fetchall()]


def close_pool() -> None:
    """Close all connections in the pool."""
    global _conn_pool
    if _conn_pool:
        _conn_pool.closeall()
        _conn_pool = None


# ============================================================
# Raw Car Data (intermediate table for Ollama → Kev pipeline)
# ============================================================

def insert_raw_car_data(
    id_raw_post: int,
    ollama_json: Dict[str, Any],
) -> Optional[int]:
    """
    Insert an Ollama extraction and mark its post processed atomically.

    Args:
        id_raw_post: Reference to the raw post ID
        ollama_json: Raw JSON data from Ollama extraction

    Returns:
        The new raw_car_data row ID
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO raw_car_data (id_raw_post, ollama_json, status)
                VALUES (%s, %s, 'pending')
                RETURNING id_raw_car_data
                """,
                (id_raw_post, json.dumps(ollama_json)),
            )
            raw_car_data_id = cur.fetchone()[0]
            cur.execute(
                """
                UPDATE raw_posts
                SET process_status = 'processed', last_processed_at = NOW()
                WHERE id_raw_post = %s
                """,
                (id_raw_post,),
            )
            return raw_car_data_id


def get_pending_raw_car_data(limit: int = 50) -> List[Dict[str, Any]]:
    """
    Get pending raw car data rows for normalization.

    Args:
        limit: Maximum number of rows to fetch

    Returns:
        List of raw car data dicts with status 'pending'
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT rcd.id_raw_car_data, rcd.id_raw_post, rcd.ollama_json,
                       rcd.created_at, rp.raw_text, ws.url AS source_url
                FROM raw_car_data rcd
                JOIN raw_posts rp ON rp.id_raw_post = rcd.id_raw_post
                JOIN web_sources ws ON ws.id_web_src = rp.id_web_source
                WHERE rcd.status = 'pending'
                ORDER BY rcd.created_at ASC
                LIMIT %s
                """,
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]


def update_raw_car_data_status(
    raw_id: int, status: str, skipped_reason: Optional[str] = None
) -> bool:
    """
    Update the status of a raw car data row after normalization.

    Args:
        raw_id: The raw_car_data row ID
        status: New status ('normalized', 'failed', 'skipped', 'invalid')
        skipped_reason: Explanation for skipped rows

    Returns:
        True if a row was updated
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE raw_car_data
                SET status = %s,
                    process_at = NOW(),
                    skipped_reason = CASE
                        WHEN %s IN ('skipped', 'invalid') THEN %s
                        ELSE NULL
                    END
                WHERE id_raw_car_data = %s
                """,
                (status, status, skipped_reason, raw_id),
            )
            return cur.rowcount > 0


def get_source_url_by_post_id(post_id: int) -> Optional[str]:
    """
    Get the source URL for a given post ID.

    Args:
        post_id: Raw post ID

    Returns:
        Source URL or None
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ws.url FROM raw_posts rp "
                "JOIN web_sources ws ON rp.id_web_source = ws.id_web_src "
                "WHERE rp.id_raw_post = %s",
                (post_id,),
            )
            row = cur.fetchone()
            return row[0] if row else None


# ============================================================
# Field Validations (Kev normalization rules)
# ============================================================

def get_field_validations() -> Dict[str, Any]:
    """
    Get all field validation rules from the database.

    Returns:
        Dict mapping field_name to validation_rules (JSONB as dict)
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT field_name, validation_rules FROM field_validations ORDER BY field_name"
            )
            rows = cur.fetchall()
            return {row['field_name']: row['validation_rules'] for row in rows}


def get_field_validation(field_name: str) -> Optional[Dict[str, Any]]:
    """
    Get validation rules for a specific field.

    Args:
        field_name: The field name (e.g., 'fuel_type', 'transmission')

    Returns:
        Dict with validation_rules or None if not found
    """
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT validation_rules FROM field_validations WHERE field_name = %s",
                (field_name,),
            )
            row = cur.fetchone()
            return row['validation_rules'] if row else None


def insert_field_validation(field_name: str, rules: Dict[str, Any]) -> bool:
    """
    Insert or update validation rules for a field.

    Uses INSERT ... ON CONFLICT DO UPDATE to upsert the rules.

    Args:
        field_name: The field name (e.g., 'fuel_type', 'transmission')
        rules: Dict with validation rules (will be stored as JSONB)

    Returns:
        True if the row was inserted or updated successfully
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO field_validations (field_name, validation_rules)
                VALUES (%s, %s)
                ON CONFLICT (field_name)
                DO UPDATE SET validation_rules = %s, updated_at = NOW()
                """,
                (field_name, json.dumps(rules), json.dumps(rules)),
            )
        return True
