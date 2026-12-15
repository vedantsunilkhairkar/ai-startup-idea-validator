"""PostgreSQL database connection module using asyncpg."""

import asyncio
import json
import logging
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List

import asyncpg
from app.config import settings

logger = logging.getLogger(__name__)

pool: Optional[asyncpg.Pool] = None
_pool_loop: Optional[asyncio.AbstractEventLoop] = None
_schema_initialized: bool = False
_loop_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()

_UPDATABLE_USER_COLUMNS = frozenset({"name", "email", "password_hash", "role", "last_login_at"})


def _get_loop_lock(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    lock = _loop_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_locks[loop] = lock
    return lock


async def close_pool() -> None:
    """Close the global asyncpg connection pool if open on the current event loop."""
    global pool, _pool_loop, _schema_initialized
    if pool is None:
        _pool_loop = None
        return

    current_loop = asyncio.get_running_loop()
    try:
        if _pool_loop is current_loop and not current_loop.is_closed() and not pool._closed:
            await pool.close()
        else:
            pool.terminate()
    except Exception as e:
        logger.debug(f"Error closing PostgreSQL pool: {e}")
    finally:
        pool = None
        _pool_loop = None
        _schema_initialized = False


async def get_pool() -> Optional[asyncpg.Pool]:
    """Get or create the global asyncpg connection pool for the active event loop."""
    global pool, _pool_loop, _schema_initialized
    current_loop = asyncio.get_running_loop()
    lock = _get_loop_lock(current_loop)

    created_new_pool = False
    async with lock:
        pool_invalid = (
            pool is None
            or pool._closed
            or _pool_loop is None
            or _pool_loop.is_closed()
            or _pool_loop is not current_loop
        )
        if pool_invalid:
            if pool is not None:
                try:
                    if _pool_loop is current_loop and not pool._closed:
                        await pool.close()
                    else:
                        pool.terminate()
                except Exception:
                    pass
                pool = None
                _pool_loop = None

            try:
                pool = await asyncpg.create_pool(
                    dsn=settings.postgres_dsn,
                    min_size=2,
                    max_size=10,
                    command_timeout=10,
                )
                _pool_loop = current_loop
                created_new_pool = True
            except Exception as e:
                logger.error(f"Failed to create asyncpg connection pool: {e}")
                pool = None
                _pool_loop = None
                return None
        active_pool = pool

    if (created_new_pool or not _schema_initialized) and active_pool is not None:
        await _ensure_schema(active_pool)
    return active_pool


async def check_db_connection() -> bool:
    """Verifies that the PostgreSQL server is reachable."""
    try:
        p = await get_pool()
        if p is None:
            return False
        async with p.acquire() as conn:
            val = await conn.fetchval("SELECT 1")
            return val == 1
    except Exception as e:
        logger.warning(f"PostgreSQL connection check failed: {e}")
        return False


async def _ensure_schema(p: asyncpg.Pool) -> bool:
    """Create required PostgreSQL tables and indexes once per runtime if missing."""
    global _schema_initialized
    if _schema_initialized:
        return True
    try:
        async with p.acquire() as conn:
            # Create users table
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id VARCHAR(36) PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role VARCHAR(50) NOT NULL DEFAULT 'user',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_login_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            """)

            # Create validations table
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS validations (
                    id VARCHAR(36) PRIMARY KEY,
                    user_id VARCHAR(36),
                    title TEXT,
                    idea TEXT NOT NULL,
                    target_audience TEXT,
                    industry TEXT,
                    constraints JSONB DEFAULT '[]'::jsonb,
                    validation_score INT,
                    launch_readiness_verdict TEXT,
                    scores_breakdown JSONB DEFAULT '{}'::jsonb,
                    idea_extraction JSONB DEFAULT '{}'::jsonb,
                    market_trends JSONB DEFAULT '{}'::jsonb,
                    news_headlines JSONB DEFAULT '[]'::jsonb,
                    competitors JSONB DEFAULT '[]'::jsonb,
                    swot_analysis JSONB DEFAULT '{}'::jsonb,
                    mvp_recommendation JSONB DEFAULT '{}'::jsonb,
                    risks JSONB DEFAULT '[]'::jsonb,
                    visual_statistics JSONB DEFAULT '{}'::jsonb,
                    report JSONB DEFAULT '{}'::jsonb,
                    errors JSONB DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_validations_user_created ON validations(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_validations_created_at ON validations(created_at DESC);
            """)
        _schema_initialized = True
        logger.info("PostgreSQL tables and indexes successfully initialized.")
        return True
    except Exception as e:
        logger.warning(f"Database setup error: {e}")
        return False


async def setup_database() -> bool:
    """Initializes PostgreSQL tables and indexes."""
    global _schema_initialized
    _schema_initialized = False
    p = await get_pool()
    if p is None:
        return False
    return await _ensure_schema(p)


def _to_json_str(val: Any, default: str = "{}") -> str:
    if isinstance(val, (dict, list)):
        return json.dumps(val)
    if val is None:
        return default
    return str(val)


def _coerce_score(val: Any, default: int = 70) -> int:
    if val is None:
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    if not row:
        return {}
    d = dict(row)
    for json_col in [
        "constraints", "scores_breakdown", "idea_extraction", "market_trends",
        "news_headlines", "competitors", "swot_analysis", "mvp_recommendation",
        "risks", "visual_statistics", "report", "errors"
    ]:
        if json_col in d and isinstance(d[json_col], str):
            try:
                d[json_col] = json.loads(d[json_col])
            except Exception:
                pass
    if "created_at" in d and isinstance(d["created_at"], datetime):
        d["created_at"] = d["created_at"].isoformat()
    if "last_login_at" in d and isinstance(d["last_login_at"], datetime):
        d["last_login_at"] = d["last_login_at"].isoformat()
    return d


class UsersRepository:
    @staticmethod
    async def find_one(filter_dict: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        p = await get_pool()
        if not p:
            return None
        async with p.acquire() as conn:
            if "id" in filter_dict or "_id" in filter_dict:
                user_id = str(filter_dict.get("id") or filter_dict.get("_id"))
                row = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
            elif "email" in filter_dict:
                row = await conn.fetchrow("SELECT * FROM users WHERE email = $1", filter_dict["email"].lower())
            else:
                return None
            return _row_to_dict(row) if row else None

    @staticmethod
    async def insert_one(user_doc: Dict[str, Any]) -> str:
        p = await get_pool()
        if not p:
            raise RuntimeError("Database pool not available")
        user_id = user_doc.get("id") or str(uuid.uuid4())
        created_at = user_doc.get("created_at") or datetime.now(timezone.utc)
        last_login_at = user_doc.get("last_login_at") or created_at
        async with p.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO users (id, name, email, password_hash, role, created_at, last_login_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                user_id,
                user_doc.get("name", ""),
                user_doc.get("email", "").lower(),
                user_doc.get("password_hash", ""),
                user_doc.get("role", "user"),
                created_at,
                last_login_at,
            )
        return user_id

    @staticmethod
    async def update_one(filter_dict: Dict[str, Any], update_dict: Dict[str, Any]) -> None:
        p = await get_pool()
        if not p:
            return
        sets = update_dict.get("$set", {})
        if not sets:
            return

        invalid_cols = set(sets.keys()) - _UPDATABLE_USER_COLUMNS
        if invalid_cols:
            raise ValueError(f"Unsupported user update columns: {sorted(invalid_cols)}")

        user_id = str(filter_dict.get("id") or filter_dict.get("_id") or "")
        email = filter_dict.get("email")
        if not user_id and not email:
            return

        assignments = []
        values: List[Any] = []
        for idx, (col, val) in enumerate(sets.items(), start=1):
            if col == "email" and isinstance(val, str):
                val = val.lower()
            assignments.append(f"{col} = ${idx}")
            values.append(val)

        where_idx = len(values) + 1
        if user_id:
            where_clause = f"id = ${where_idx}"
            values.append(user_id)
        else:
            where_clause = f"email = ${where_idx}"
            values.append(str(email).lower())

        query = f"UPDATE users SET {', '.join(assignments)} WHERE {where_clause}"
        async with p.acquire() as conn:
            await conn.execute(query, *values)

    @staticmethod
    async def count_documents(filter_dict: Optional[Dict[str, Any]] = None) -> int:
        p = await get_pool()
        if not p:
            return 0
        filter_dict = filter_dict or {}
        role = filter_dict.get("role")
        async with p.acquire() as conn:
            if role:
                return await conn.fetchval("SELECT COUNT(*) FROM users WHERE role = $1", role)
            query = filter_dict.get("query")
            if query:
                pattern = f"%{query}%"
                return await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE name ILIKE $1 OR email ILIKE $1", pattern
                )
            return await conn.fetchval("SELECT COUNT(*) FROM users")

    @staticmethod
    async def find(query: str = "", skip: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        p = await get_pool()
        if not p:
            return []
        async with p.acquire() as conn:
            if query.strip():
                pattern = f"%{query.strip()}%"
                rows = await conn.fetch(
                    """
                    SELECT id, name, email, role, created_at, last_login_at
                    FROM users
                    WHERE name ILIKE $1 OR email ILIKE $1
                    ORDER BY created_at DESC
                    OFFSET $2 LIMIT $3
                    """,
                    pattern, skip, limit
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, name, email, role, created_at, last_login_at
                    FROM users
                    ORDER BY created_at DESC
                    OFFSET $1 LIMIT $2
                    """,
                    skip, limit
                )
            return [_row_to_dict(r) for r in rows]


class ValidationsRepository:
    @staticmethod
    async def insert_one(doc: Dict[str, Any]) -> str:
        p = await get_pool()
        if not p:
            raise RuntimeError("Database pool not available")
        val_id = doc.get("id") or str(uuid.uuid4())
        created_at = doc.get("created_at")
        if isinstance(created_at, str):
            try:
                created_at = datetime.fromisoformat(created_at)
            except Exception:
                created_at = datetime.now(timezone.utc)
        elif not isinstance(created_at, datetime):
            created_at = datetime.now(timezone.utc)

        async with p.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO validations (
                    id, user_id, title, idea, target_audience, industry,
                    constraints, validation_score, launch_readiness_verdict,
                    scores_breakdown, idea_extraction, market_trends,
                    news_headlines, competitors, swot_analysis,
                    mvp_recommendation, risks, visual_statistics,
                    report, errors, created_at
                ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7::jsonb, $8, $9,
                    $10::jsonb, $11::jsonb, $12::jsonb,
                    $13::jsonb, $14::jsonb, $15::jsonb,
                    $16::jsonb, $17::jsonb, $18::jsonb,
                    $19::jsonb, $20::jsonb, $21
                )
                """,
                val_id,
                doc.get("user_id"),
                doc.get("title") or "Untitled Venture",
                doc.get("idea") or "",
                doc.get("target_audience") or "",
                doc.get("industry") or "",
                _to_json_str(doc.get("constraints"), default="[]"),
                _coerce_score(doc.get("validation_score"), default=70),
                doc.get("launch_readiness_verdict") or "Requires Refinement",
                _to_json_str(doc.get("scores_breakdown"), default="{}"),
                _to_json_str(doc.get("idea_extraction"), default="{}"),
                _to_json_str(doc.get("market_trends"), default="{}"),
                _to_json_str(doc.get("news_headlines"), default="[]"),
                _to_json_str(doc.get("competitors"), default="[]"),
                _to_json_str(doc.get("swot_analysis"), default="{}"),
                _to_json_str(doc.get("mvp_recommendation"), default="{}"),
                _to_json_str(doc.get("risks"), default="[]"),
                _to_json_str(doc.get("visual_statistics"), default="{}"),
                _to_json_str(doc.get("report"), default="{}"),
                _to_json_str(doc.get("errors"), default="[]"),
                created_at,
            )
        return val_id

    @staticmethod
    async def find_one(filter_dict: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        p = await get_pool()
        if not p:
            return None
        val_id = str(filter_dict.get("id") or filter_dict.get("_id") or "")
        async with p.acquire() as conn:
            if val_id:
                row = await conn.fetchrow("SELECT * FROM validations WHERE id = $1", val_id)
            elif "user_id" in filter_dict and "created_at_gte" in filter_dict:
                row = await conn.fetchrow(
                    """
                    SELECT * FROM validations
                    WHERE user_id = $1 AND title = $2 AND idea = $3 AND created_at >= $4
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    filter_dict["user_id"],
                    filter_dict.get("title"),
                    filter_dict.get("idea"),
                    filter_dict["created_at_gte"],
                )
            else:
                return None
            return _row_to_dict(row) if row else None

    @staticmethod
    async def find_by_user(user_id: str) -> List[Dict[str, Any]]:
        p = await get_pool()
        if not p:
            return []
        async with p.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM validations WHERE user_id = $1 ORDER BY created_at DESC",
                str(user_id)
            )
            return [_row_to_dict(r) for r in rows]

    @staticmethod
    async def delete_one(val_id: str, user_id: str) -> bool:
        p = await get_pool()
        if not p:
            return False
        async with p.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM validations WHERE id = $1 AND user_id = $2",
                str(val_id), str(user_id)
            )
            try:
                return int(res.split()[-1]) > 0
            except (ValueError, IndexError):
                return False

    @staticmethod
    async def count_documents(since: Optional[datetime] = None, query: str = "") -> int:
        p = await get_pool()
        if not p:
            return 0
        async with p.acquire() as conn:
            if since:
                return await conn.fetchval("SELECT COUNT(*) FROM validations WHERE created_at >= $1", since)
            if query.strip():
                pattern = f"%{query.strip()}%"
                return await conn.fetchval(
                    """
                    SELECT COUNT(*) FROM validations
                    WHERE title ILIKE $1 OR idea ILIKE $1 OR industry ILIKE $1
                    """,
                    pattern
                )
            return await conn.fetchval("SELECT COUNT(*) FROM validations")

    @staticmethod
    async def get_overview_stats() -> Dict[str, Any]:
        p = await get_pool()
        if not p:
            return {}
        now = datetime.now(timezone.utc)
        seven_days_ago = now - timedelta(days=7)
        thirty_days_ago = now - timedelta(days=30)

        async with p.acquire() as conn:
            total_validations = await conn.fetchval("SELECT COUNT(*) FROM validations") or 0
            validations_7d = await conn.fetchval("SELECT COUNT(*) FROM validations WHERE created_at >= $1", seven_days_ago) or 0
            validations_30d = await conn.fetchval("SELECT COUNT(*) FROM validations WHERE created_at >= $1", thirty_days_ago) or 0
            avg_score = await conn.fetchval("SELECT AVG(validation_score) FROM validations") or 0
            active_users_30d = await conn.fetchval(
                "SELECT COUNT(DISTINCT user_id) FROM validations WHERE created_at >= $1 AND user_id IS NOT NULL",
                thirty_days_ago
            ) or 0

            # Daily validations for last 14 days (bucketed in UTC)
            daily_rows = await conn.fetch(
                """
                SELECT TO_CHAR(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day, COUNT(*) AS count
                FROM validations
                WHERE created_at >= $1
                GROUP BY day
                """,
                now - timedelta(days=13)
            )
            daily_counts = {r["day"]: r["count"] for r in daily_rows}
            daily_validations = [
                {
                    "date": (now.date() - timedelta(days=offset)).isoformat(),
                    "count": daily_counts.get((now.date() - timedelta(days=offset)).isoformat(), 0)
                }
                for offset in range(13, -1, -1)
            ]

            # Top industries
            industry_rows = await conn.fetch(
                """
                SELECT industry, COUNT(*) AS count
                FROM validations
                WHERE industry IS NOT NULL AND industry != ''
                GROUP BY industry
                ORDER BY count DESC
                LIMIT 6
                """
            )
            top_industries = [{"industry": r["industry"], "count": r["count"]} for r in industry_rows]

            # Recent 8 validations with owner info
            recent_rows = await conn.fetch(
                """
                SELECT v.id, v.title, v.idea, v.industry, v.validation_score,
                       v.launch_readiness_verdict, v.created_at, v.user_id,
                       u.name AS user_name, u.email AS user_email
                FROM validations v
                LEFT JOIN users u ON v.user_id = u.id
                ORDER BY v.created_at DESC
                LIMIT 8
                """
            )
            recent_validations = []
            for r in recent_rows:
                rd = dict(r)
                if isinstance(rd["created_at"], datetime):
                    rd["created_at"] = rd["created_at"].isoformat()
                if not rd.get("user_name"):
                    rd["user_name"] = "Guest / deleted account"
                recent_validations.append(rd)

            return {
                "total_validations": total_validations,
                "validations_7d": validations_7d,
                "validations_30d": validations_30d,
                "average_score": round(float(avg_score), 1),
                "active_users_30d": active_users_30d,
                "daily_validations": daily_validations,
                "top_industries": top_industries,
                "recent_validations": recent_validations,
            }

    @staticmethod
    async def list_admin_validations(query: str = "", skip: int = 0, limit: int = 30) -> List[Dict[str, Any]]:
        p = await get_pool()
        if not p:
            return []
        async with p.acquire() as conn:
            if query.strip():
                pattern = f"%{query.strip()}%"
                rows = await conn.fetch(
                    """
                    SELECT v.id, v.title, v.idea, v.industry, v.validation_score,
                           v.launch_readiness_verdict, v.created_at, v.user_id,
                           u.name AS user_name, u.email AS user_email
                    FROM validations v
                    LEFT JOIN users u ON v.user_id = u.id
                    WHERE v.title ILIKE $1 OR v.idea ILIKE $1 OR v.industry ILIKE $1
                          OR u.name ILIKE $1 OR u.email ILIKE $1
                    ORDER BY v.created_at DESC
                    OFFSET $2 LIMIT $3
                    """,
                    pattern, skip, limit
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT v.id, v.title, v.idea, v.industry, v.validation_score,
                           v.launch_readiness_verdict, v.created_at, v.user_id,
                           u.name AS user_name, u.email AS user_email
                    FROM validations v
                    LEFT JOIN users u ON v.user_id = u.id
                    ORDER BY v.created_at DESC
                    OFFSET $1 LIMIT $2
                    """,
                    skip, limit
                )
            result = []
            for r in rows:
                d = dict(r)
                if isinstance(d["created_at"], datetime):
                    d["created_at"] = d["created_at"].isoformat()
                if not d.get("user_name"):
                    d["user_name"] = "Guest / deleted account"
                result.append(d)
            return result


def format_doc(doc: dict) -> dict:
    """Helper to ensure clean dict for JSON serialization."""
    if not doc:
        return doc
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc["_id"])
        del doc["_id"]
    return doc
