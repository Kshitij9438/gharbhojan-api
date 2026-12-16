from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PlatformConfig


async def get_or_create_platform_config(db: AsyncSession) -> PlatformConfig:
    """Bug 1: Always return a flushed PlatformConfig row so column defaults are populated."""
    cfg = (
        await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))
    ).scalar_one_or_none()
    if cfg is not None:
        return cfg
    cfg = PlatformConfig(key="default")
    db.add(cfg)
    await db.flush()
    return cfg