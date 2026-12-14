"""PostgreSQL integration and repository tests."""

import uuid
from datetime import datetime, timezone

import pytest
from app.database import (
    UsersRepository,
    ValidationsRepository,
    check_db_connection,
    close_pool,
    get_pool,
    setup_database,
)


@pytest.mark.asyncio
async def test_postgres_connection_and_setup():
    assert await check_db_connection() is True
    assert await setup_database() is True
    await close_pool()


@pytest.mark.asyncio
async def test_postgres_pool_survives_new_event_loop():
    """Verify get_pool recreates pool cleanly on a fresh pytest-asyncio event loop."""
    assert await check_db_connection() is True
    await close_pool()


@pytest.mark.asyncio
async def test_users_and_validations_crud_roundtrip():
    user_id = str(uuid.uuid4())
    email = f"pg_test_{user_id[:8]}@example.com"
    val_id = str(uuid.uuid4())

    try:
        inserted_user_id = await UsersRepository.insert_one({
            "id": user_id,
            "name": "Postgres Tester",
            "email": email,
            "password_hash": "hashed-secret",
            "role": "user",
        })
        assert inserted_user_id == user_id

        fetched_user = await UsersRepository.find_one({"email": email.upper()})
        assert fetched_user is not None
        assert fetched_user["id"] == user_id
        assert fetched_user["email"] == email

        await UsersRepository.update_one(
            {"id": user_id},
            {"$set": {"name": "Updated Tester", "last_login_at": datetime.now(timezone.utc)}},
        )
        updated_user = await UsersRepository.find_one({"id": user_id})
        assert updated_user is not None
        assert updated_user["name"] == "Updated Tester"

        with pytest.raises(ValueError, match="Unsupported user update columns"):
            await UsersRepository.update_one({"id": user_id}, {"$set": {"id = 'x' --": "bad"}})

        inserted_val_id = await ValidationsRepository.insert_one({
            "id": val_id,
            "user_id": user_id,
            "title": "PG Test Venture",
            "idea": "Automated PostgreSQL health & schema monitor for startups.",
            "target_audience": None,
            "industry": "DevTools",
            "constraints": None,
            "validation_score": 82.6,
            "launch_readiness_verdict": "Ready to Launch",
            "scores_breakdown": {"market_demand": 85},
            "report": {"summary": "Strong fit"},
        })
        assert inserted_val_id == val_id

        fetched_val = await ValidationsRepository.find_one({"id": val_id})
        assert fetched_val is not None
        assert fetched_val["validation_score"] == 83
        assert fetched_val["constraints"] == []
        assert fetched_val["scores_breakdown"] == {"market_demand": 85}

        user_vals = await ValidationsRepository.find_by_user(user_id)
        assert any(v["id"] == val_id for v in user_vals)

        overview = await ValidationsRepository.get_overview_stats()
        assert overview["total_validations"] >= 1
        assert len(overview["daily_validations"]) == 14

        deleted = await ValidationsRepository.delete_one(val_id, user_id)
        assert deleted is True
        assert await ValidationsRepository.find_one({"id": val_id}) is None
    finally:
        p = await get_pool()
        if p:
            async with p.acquire() as conn:
                await conn.execute("DELETE FROM validations WHERE id = $1", val_id)
                await conn.execute("DELETE FROM users WHERE id = $1", user_id)
        await close_pool()
