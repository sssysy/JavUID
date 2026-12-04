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


class PikPakUser(BaseModel, table=True):
    """PikPak 扫码登录态存储表（保存 OAuth2 令牌、设备标识与风控令牌）。"""

    __table_args__ = {"extend_existing": True}

    account: str = Field(default="", title="PikPak 账号")
    pikpak_user_id: str = Field(default="", title="PikPak 用户 ID")
    client_id: str = Field(default="YUMx5nI8ZU8Ap8pm", title="客户端 ID")
    device_id: str = Field(default="", title="设备 ID")
    device_sign: str = Field(default="", title="设备签名")
    access_token: str = Field(default="", title="访问令牌")
    refresh_token: str = Field(default="", title="刷新令牌")
    expires_at: int = Field(default=0, title="访问令牌过期时间戳")
    captcha_token: str = Field(default="", title="风控令牌")
    captcha_expires_at: int = Field(default=0, title="风控令牌过期时间戳")
    status: str = Field(default="valid", title="令牌状态")
    updated_at: int = Field(default=0, title="更新时间戳")

    @classmethod
    @with_read_session
    async def get_by_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
    ) -> Optional["PikPakUser"]:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    @with_read_session
    async def get_any_valid(cls, session: AsyncSession) -> Optional["PikPakUser"]:
        stmt = (
            select(cls)
            .where(col(cls.status) == "valid", col(cls.refresh_token) != "")
            .order_by(col(cls.updated_at).desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    @with_read_session
    async def get_all_valid(cls, session: AsyncSession) -> list["PikPakUser"]:
        stmt = (
            select(cls)
            .where(col(cls.status) == "valid", col(cls.refresh_token) != "")
            .order_by(col(cls.updated_at).asc())
        )
        result = await session.execute(stmt)
        rows = result.scalars().all()
        return [row for row in rows if isinstance(row, cls)]

    @classmethod
    @with_session
    async def upsert_session(
        cls,
        session: AsyncSession,
        *,
        user_id: str,
        bot_id: str,
        account: str,
        pikpak_user_id: str,
        client_id: str,
        device_id: str,
        device_sign: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        captcha_token: str = "",
        captcha_expires_at: int = 0,
        status: str = "valid",
    ) -> "PikPakUser":
        now = int(time.time())
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if isinstance(existing, cls):
            existing.account = account
            existing.pikpak_user_id = pikpak_user_id
            existing.client_id = client_id
            existing.device_id = device_id
            existing.device_sign = device_sign
            existing.access_token = access_token
            existing.refresh_token = refresh_token
            existing.expires_at = expires_at
            existing.captcha_token = captcha_token
            existing.captcha_expires_at = captcha_expires_at
            existing.status = status
            existing.updated_at = now
            session.add(existing)
            return existing
        record = cls(
            user_id=user_id,
            bot_id=bot_id,
            account=account,
            pikpak_user_id=pikpak_user_id,
            client_id=client_id,
            device_id=device_id,
            device_sign=device_sign,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            captcha_token=captcha_token,
            captcha_expires_at=captcha_expires_at,
            status=status,
            updated_at=now,
        )
        session.add(record)
        return record

    @classmethod
    @with_session
    async def update_tokens(
        cls,
        session: AsyncSession,
        *,
        user_id: str,
        bot_id: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        pikpak_user_id: str = "",
        account: str = "",
        clear_captcha: bool = False,
    ) -> Optional["PikPakUser"]:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if not isinstance(existing, cls):
            return None
        existing.access_token = access_token
        existing.refresh_token = refresh_token
        existing.expires_at = expires_at
        if pikpak_user_id:
            existing.pikpak_user_id = pikpak_user_id
        if account:
            existing.account = account
        if clear_captcha:
            existing.captcha_token = ""
            existing.captcha_expires_at = 0
        existing.status = "valid"
        existing.updated_at = int(time.time())
        session.add(existing)
        return existing

    @classmethod
    @with_session
    async def update_captcha(
        cls,
        session: AsyncSession,
        *,
        user_id: str,
        bot_id: str,
        captcha_token: str,
        captcha_expires_at: int,
    ) -> bool:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if not isinstance(existing, cls):
            return False
        existing.captcha_token = captcha_token
        existing.captcha_expires_at = captcha_expires_at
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
class PikPakUserAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="PikPak 登录管理",
        icon="fa fa-cloud",
    )
    model = PikPakUser
