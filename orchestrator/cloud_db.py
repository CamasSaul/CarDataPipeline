"""
Cloud database connection pool and helper functions for Neon PostgreSQL.
Handles the `cars` table stored in Neon cloud, independent of the local PostgreSQL.
"""

import logging
from typing import List, Dict, Any, Optional

import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)

# Global connection pool for Neon cloud database (initialized once)
_cloud_pool: Optional[pool.ThreadedConnectionPool] = None


def get_cloud_dsn(config: Dict[str, Any]) -> Optional[str]:
    """
    Build a Neon PostgreSQL DSN from config dict.

    Args:
        config: Dict with 'postgres_cloud' section from settings.yaml

    Returns:
        PostgreSQL connection string, or None if not configured
    """
    pg = config.get('postgres_cloud', {})
    host = pg.get('host', '')
    if not host:
        return None
    return (
        f"host={pg.get('host', '')} "
        f"port={pg.get('port', 5432)} "
        f"dbname={pg.get('database', '')} "
        f"user={pg.get('user', '')} "
        f"password={pg.get('password', '')} "
        f"sslmode=require"
    )


def init_cloud_pool(dsn: str, min_conn: int = 1, max_conn: int = 5) -> None:
    """
    Initialize the Neon cloud connection pool with SSL.

    Args:
        dsn: PostgreSQL connection string with sslmode=require
        min_conn: Minimum number of connections
        max_conn: Maximum number of connections
    """
    global _cloud_pool
    if _cloud_pool is None:
        try:
            _cloud_pool = pool.ThreadedConnectionPool(min_conn, max_conn, dsn)
            logger.info("Cloud database pool initialized successfully.")
        except Exception as e:
            logger.error(f"Failed to initialize cloud database pool: {e}")
            raise


def is_cloud_pool_initialized() -> bool:
    """Check if the cloud connection pool is available."""
    return _cloud_pool is not None


def close_cloud_pool() -> None:
    """Close all connections in the cloud pool."""
    global _cloud_pool
    if _cloud_pool:
        _cloud_pool.closeall()
        _cloud_pool = None
        logger.info("Cloud database pool closed.")


def _get_cloud_connection():
    """Get a connection from the cloud pool."""
    if _cloud_pool is None:
        raise RuntimeError("Cloud connection pool not initialized. Set NEON_* env vars and call init_cloud_pool().")
    return _cloud_pool.getconn()


def _put_cloud_connection(conn) -> None:
    """Return a connection to the cloud pool."""
    if _cloud_pool and conn:
        _cloud_pool.putconn(conn)


# ============================================================
# Cars - Upsert
# ============================================================

def upsert_car(car_data: Dict[str, Any]) -> bool:
    """
    Insert or update a car record in Neon using id_raw_car_data as the unique key.

    Args:
        car_data: Dict with car fields (make, model, year, price, etc.)

    Returns:
        True if the operation succeeded
    """
    conn = None
    try:
        conn = _get_cloud_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cars (
                    id_raw_car_data, make, model, trim, body_type, year, price, mileage,
                    fuel_type, transmission, color, location
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (id_raw_car_data) DO UPDATE SET
                    make = EXCLUDED.make,
                    model = EXCLUDED.model,
                    trim = EXCLUDED.trim,
                    body_type = EXCLUDED.body_type,
                    year = EXCLUDED.year,
                    price = EXCLUDED.price,
                    mileage = EXCLUDED.mileage,
                    fuel_type = EXCLUDED.fuel_type,
                    transmission = EXCLUDED.transmission,
                    color = EXCLUDED.color,
                    location = EXCLUDED.location
                """,
                (
                    car_data.get('id_raw_car_data'),
                    car_data.get('make'),
                    car_data.get('model'),
                    car_data.get('trim'),
                    car_data.get('body_type'),
                    car_data.get('year'),
                    car_data.get('price'),
                    car_data.get('mileage'),
                    car_data.get('fuel_type'),
                    car_data.get('transmission'),
                    car_data.get('color'),
                    car_data.get('location'),
                ),
            )
        conn.commit()
        return True
    except Exception as e:
        logger.error(f"Failed to upsert car to Neon: {e}")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return False
    finally:
        _put_cloud_connection(conn)


# ============================================================
# Cars - Query with filters
# ============================================================

def get_cars(
    make: Optional[str] = None,
    model: Optional[str] = None,
    year: Optional[int] = None,
    price_min: Optional[float] = None,
    price_max: Optional[float] = None,
    limit: int = 50,
    offset: int = 0,
    body_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Query cars from Neon with optional filters.

    Args:
        make: Filter by car make
        model: Filter by car model
        year: Filter by year
        price_min: Minimum price filter
        price_max: Maximum price filter
        limit: Maximum number of results
        offset: Number of results to skip
        body_type: Filter by vehicle body type

    Returns:
        List of car dicts
    """
    conn = None
    try:
        conn = _get_cloud_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            conditions = []
            params = []

            if make:
                conditions.append("make ILIKE %s")
                params.append(f"%{make}%")
            if model:
                conditions.append("model ILIKE %s")
                params.append(f"%{model}%")
            if body_type:
                conditions.append("body_type ILIKE %s")
                params.append(f"%{body_type}%")
            if year:
                conditions.append("year = %s")
                params.append(year)
            if price_min is not None:
                conditions.append("price >= %s")
                params.append(price_min)
            if price_max is not None:
                conditions.append("price <= %s")
                params.append(price_max)

            where_clause = ""
            if conditions:
                where_clause = "WHERE " + " AND ".join(conditions)

            query = f"""
                SELECT id_car, id_raw_car_data, make, model, trim, body_type, year, price, mileage,
                       fuel_type, transmission, color, location, created_at
                FROM cars
                {where_clause}
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
            """
            params.extend([limit, offset])
            cur.execute(query, params)
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error(f"Failed to query cars from Neon: {e}")
        return []
    finally:
        _put_cloud_connection(conn)


def get_cars_count(
    make: Optional[str] = None,
    model: Optional[str] = None,
    year: Optional[int] = None,
    price_min: Optional[float] = None,
    price_max: Optional[float] = None,
    body_type: Optional[str] = None,
) -> int:
    """
    Count cars in Neon with optional filters.

    Returns:
        Total count matching the filters
    """
    conn = None
    try:
        conn = _get_cloud_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            conditions = []
            params = []

            if make:
                conditions.append("make ILIKE %s")
                params.append(f"%{make}%")
            if model:
                conditions.append("model ILIKE %s")
                params.append(f"%{model}%")
            if body_type:
                conditions.append("body_type ILIKE %s")
                params.append(f"%{body_type}%")
            if year:
                conditions.append("year = %s")
                params.append(year)
            if price_min is not None:
                conditions.append("price >= %s")
                params.append(price_min)
            if price_max is not None:
                conditions.append("price <= %s")
                params.append(price_max)

            where_clause = ""
            if conditions:
                where_clause = "WHERE " + " AND ".join(conditions)

            cur.execute(f"SELECT COUNT(*) AS total FROM cars {where_clause}", params)
            row = cur.fetchone()
            return row['total'] if row else 0
    except Exception as e:
        logger.error(f"Failed to count cars from Neon: {e}")
        return 0
    finally:
        _put_cloud_connection(conn)


# ============================================================
# Cars - Statistics
# ============================================================

def get_car_stats() -> Dict[str, Any]:
    """
    Get aggregated statistics for cars in Neon.

    Returns:
        Dict with total count, top makes, average price, year distribution
    """
    conn = None
    try:
        conn = _get_cloud_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Total count and average price
            cur.execute("""
                SELECT
                    COUNT(*) AS total_cars,
                    COALESCE(AVG(price), 0) AS avg_price,
                    COALESCE(MIN(price), 0) AS min_price,
                    COALESCE(MAX(price), 0) AS max_price
                FROM cars
            """)
            summary = dict(cur.fetchone())

            # Top makes
            cur.execute("""
                SELECT make, COUNT(*) AS count
                FROM cars
                WHERE make IS NOT NULL AND make != ''
                GROUP BY make
                ORDER BY count DESC
                LIMIT 10
            """)
            top_makes = [dict(row) for row in cur.fetchall()]

            # Year distribution
            cur.execute("""
                SELECT year, COUNT(*) AS count
                FROM cars
                WHERE year IS NOT NULL
                GROUP BY year
                ORDER BY year DESC
                LIMIT 15
            """)
            year_distribution = [dict(row) for row in cur.fetchall()]

            # Fuel type distribution
            cur.execute("""
                SELECT fuel_type, COUNT(*) AS count
                FROM cars
                WHERE fuel_type IS NOT NULL AND fuel_type != ''
                GROUP BY fuel_type
                ORDER BY count DESC
                LIMIT 10
            """)
            fuel_distribution = [dict(row) for row in cur.fetchall()]

            return {
                'summary': summary,
                'top_makes': top_makes,
                'year_distribution': year_distribution,
                'fuel_distribution': fuel_distribution,
            }
    except Exception as e:
        logger.error(f"Failed to get car stats from Neon: {e}")
        return {
            'summary': {'total_cars': 0, 'avg_price': 0, 'min_price': 0, 'max_price': 0},
            'top_makes': [],
            'year_distribution': [],
            'fuel_distribution': [],
        }
    finally:
        _put_cloud_connection(conn)
