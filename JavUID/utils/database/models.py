from __future__ import annotations

import time
from typing import Optional

from sqlmodel import Field, col, delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.webconsole.mount_app import PageSchema, GsAdminModel, site
from gsuid_core.utils.database.base_models import (
    BaseModel,
    with_session,
    with_read_session,
)


class JavDBUser(BaseModel, table=True):
    """JavDB 登录态存储表（仅保存会话 Cookie，不存储明文密码）。"""

    __table_args__ = {"extend_existing": True}

    account: str = Field(default="", title="JavDB 账号")
    cookie: str = Field(default="", title="登录态 Cookie")
    status: str = Field(default="valid", title="令牌状态")
    updated_at: int = Field(default=0, title="更新时间戳")

    @classmethod
    @with_read_session
    async def get_by_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
    ) -> Optional["JavDBUser"]:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    @with_read_session
    async def get_any_valid(cls, session: AsyncSession) -> Optional["JavDBUser"]:
        stmt = (
            select(cls)
            .where(col(cls.status) == "valid", col(cls.cookie) != "")
            .order_by(col(cls.updated_at).desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    @with_session
    async def upsert_session(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        account: str,
        cookie: str,
        status: str = "valid",
    ) -> "JavDBUser":
        now = int(time.time())
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if isinstance(existing, cls):
            existing.account = account
            existing.cookie = cookie
            existing.status = status
            existing.updated_at = now
            session.add(existing)
            return existing
        record = cls(
            user_id=user_id,
            bot_id=bot_id,
            account=account,
            cookie=cookie,
            status=status,
            updated_at=now,
        )
        session.add(record)
        return record

    @classmethod
    @with_session
    async def update_cookie(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        cookie: str,
    ) -> bool:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if not isinstance(existing, cls):
            return False
        existing.cookie = cookie
        existing.status = "valid"
        existing.updated_at = int(time.time())
        session.add(existing)
        return True

    @classmethod
    @with_session
    async def mark_invalid(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
    ) -> bool:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if not isinstance(existing, cls):
            return False
        existing.status = "invalid"
        existing.updated_at = int(time.time())
        session.add(existing)
        return True

    @classmethod
    @with_session
    async def delete_by_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
    ) -> int:
        stmt = delete(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        return result.rowcount if isinstance(result, CursorResult) else 0


@site.register_admin
class JavDBUserAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="JavDB 登录管理",
        icon="fa fa-key",
    )
    model = JavDBUser
