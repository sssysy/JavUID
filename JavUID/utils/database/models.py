from __future__ import annotations

import time
import asyncio
from typing import Optional

from sqlmodel import Field, col, delete, select
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.logger import logger
from gsuid_core.webconsole.mount_app import PageSchema, GsAdminModel, site
from gsuid_core.utils.database.base_models import (
    BaseModel,
    with_session,
    with_read_session,
)

_LEGACY_MIGRATED = False
_LEGACY_MIGRATE_LOCK = asyncio.Lock()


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


class CloudDriveUser(BaseModel, table=True):
    """通用磁力网盘登录态存储表（支持 PikPak / 光鸭云盘等渠道的 OAuth2 令牌与设备标识）。"""

    __table_args__ = {"extend_existing": True}

    provider: str = Field(default="pikpak", title="网盘渠道")
    account: str = Field(default="", title="网盘账号")
    remote_user_id: str = Field(default="", title="网盘用户 ID")
    client_id: str = Field(default="", title="客户端 ID")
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
    @with_session
    async def _migrate_legacy_pikpak_rows(cls, session: AsyncSession) -> int:
        try:
            legacy_result = await session.execute(
                text(
                    "SELECT user_id, bot_id, account, pikpak_user_id, client_id, "
                    "device_id, device_sign, access_token, refresh_token, expires_at, "
                    "captcha_token, captcha_expires_at, status, updated_at "
                    "FROM pikpakuser"
                )
            )
        except SQLAlchemyError:
            return 0

        rows = legacy_result.mappings().all()
        migrated = 0
        for row in rows:
            uid = str(row["user_id"] or "")
            bid = str(row["bot_id"] or "")
            if not uid or not bid:
                continue
            existing_stmt = select(cls).where(
                col(cls.user_id) == uid,
                col(cls.bot_id) == bid,
                col(cls.provider) == "pikpak",
            )
            existing_res = await session.execute(existing_stmt)
            if existing_res.scalar_one_or_none() is not None:
                continue
            session.add(
                cls(
                    user_id=uid,
                    bot_id=bid,
                    provider="pikpak",
                    account=str(row["account"] or ""),
                    remote_user_id=str(row["pikpak_user_id"] or ""),
                    client_id=str(row["client_id"] or "YUMx5nI8ZU8Ap8pm"),
                    device_id=str(row["device_id"] or ""),
                    device_sign=str(row["device_sign"] or ""),
                    access_token=str(row["access_token"] or ""),
                    refresh_token=str(row["refresh_token"] or ""),
                    expires_at=int(row["expires_at"] or 0),
                    captcha_token=str(row["captcha_token"] or ""),
                    captcha_expires_at=int(row["captcha_expires_at"] or 0),
                    status=str(row["status"] or "valid"),
                    updated_at=int(row["updated_at"] or int(time.time())),
                )
            )
            migrated += 1
        return migrated

    @classmethod
    async def ensure_legacy_migrated(cls) -> None:
        """首次访问通用网盘表时，自动将旧版 pikpakuser 表中的登录态迁移进来。"""
        global _LEGACY_MIGRATED
        if _LEGACY_MIGRATED:
            return
        async with _LEGACY_MIGRATE_LOCK:
            if _LEGACY_MIGRATED:
                return
            try:
                migrated = await cls._migrate_legacy_pikpak_rows()
                if migrated > 0:
                    logger.info(f"[JavUID·数据库] 已自动迁移旧版 PikPak 账号记录 {migrated} 条至通用网盘表")
            except Exception as exc:
                logger.debug(f"[JavUID·数据库] 跳过旧版 PikPak 表迁移: {exc}")
            finally:
                _LEGACY_MIGRATED = True

    @classmethod
    @with_read_session
    async def _query_by_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        provider: str,
    ) -> Optional["CloudDriveUser"]:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    async def get_by_user(
        cls,
        user_id: str,
        bot_id: str,
        provider: str,
    ) -> Optional["CloudDriveUser"]:
        await cls.ensure_legacy_migrated()
        return await cls._query_by_user(user_id, bot_id, provider)

    @classmethod
    @with_read_session
    async def _query_any_valid(
        cls,
        session: AsyncSession,
        provider: str,
    ) -> Optional["CloudDriveUser"]:
        stmt = (
            select(cls)
            .where(
                col(cls.provider) == provider,
                col(cls.status) == "valid",
                col(cls.refresh_token) != "",
            )
            .order_by(col(cls.updated_at).desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        return row if isinstance(row, cls) else None

    @classmethod
    async def get_any_valid(cls, provider: str) -> Optional["CloudDriveUser"]:
        await cls.ensure_legacy_migrated()
        return await cls._query_any_valid(provider)

    @classmethod
    @with_read_session
    async def _query_all_valid(
        cls,
        session: AsyncSession,
        provider: Optional[str] = None,
    ) -> list["CloudDriveUser"]:
        stmt = select(cls).where(col(cls.status) == "valid", col(cls.refresh_token) != "")
        if provider:
            stmt = stmt.where(col(cls.provider) == provider)
        stmt = stmt.order_by(col(cls.updated_at).asc())
        result = await session.execute(stmt)
        rows = result.scalars().all()
        return [row for row in rows if isinstance(row, cls)]

    @classmethod
    async def get_all_valid(cls, provider: Optional[str] = None) -> list["CloudDriveUser"]:
        await cls.ensure_legacy_migrated()
        return await cls._query_all_valid(provider)

    @classmethod
    @with_session
    async def _upsert_session(
        cls,
        session: AsyncSession,
        *,
        user_id: str,
        bot_id: str,
        provider: str,
        account: str,
        remote_user_id: str,
        client_id: str,
        device_id: str,
        device_sign: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        captcha_token: str = "",
        captcha_expires_at: int = 0,
        status: str = "valid",
    ) -> "CloudDriveUser":
        now = int(time.time())
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if isinstance(existing, cls):
            existing.account = account
            existing.remote_user_id = remote_user_id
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
            provider=provider,
            account=account,
            remote_user_id=remote_user_id,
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
    async def upsert_session(
        cls,
        *,
        user_id: str,
        bot_id: str,
        provider: str,
        account: str,
        remote_user_id: str,
        client_id: str,
        device_id: str,
        device_sign: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        captcha_token: str = "",
        captcha_expires_at: int = 0,
        status: str = "valid",
    ) -> "CloudDriveUser":
        await cls.ensure_legacy_migrated()
        return await cls._upsert_session(
            user_id=user_id,
            bot_id=bot_id,
            provider=provider,
            account=account,
            remote_user_id=remote_user_id,
            client_id=client_id,
            device_id=device_id,
            device_sign=device_sign,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            captcha_token=captcha_token,
            captcha_expires_at=captcha_expires_at,
            status=status,
        )

    @classmethod
    @with_session
    async def update_tokens(
        cls,
        session: AsyncSession,
        *,
        user_id: str,
        bot_id: str,
        provider: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        remote_user_id: str = "",
        account: str = "",
        clear_captcha: bool = False,
    ) -> Optional["CloudDriveUser"]:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
        )
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()
        if not isinstance(existing, cls):
            return None
        existing.access_token = access_token
        existing.refresh_token = refresh_token
        existing.expires_at = expires_at
        if remote_user_id:
            existing.remote_user_id = remote_user_id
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
        provider: str,
        captcha_token: str,
        captcha_expires_at: int,
    ) -> bool:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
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
        provider: str,
    ) -> bool:
        stmt = select(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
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
    async def _delete_by_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        provider: str,
    ) -> int:
        stmt = delete(cls).where(
            col(cls.user_id) == user_id,
            col(cls.bot_id) == bot_id,
            col(cls.provider) == provider,
        )
        result = await session.execute(stmt)
        return result.rowcount if isinstance(result, CursorResult) else 0

    @classmethod
    async def delete_by_user(
        cls,
        user_id: str,
        bot_id: str,
        provider: str,
    ) -> int:
        await cls.ensure_legacy_migrated()
        return await cls._delete_by_user(user_id, bot_id, provider)


@site.register_admin
class CloudDriveUserAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="磁力网盘登录管理",
        icon="fa fa-cloud",
    )
    model = CloudDriveUser
