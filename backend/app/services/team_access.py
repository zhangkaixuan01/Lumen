"""Read team membership without importing HTTP handlers or changing the transaction."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.team import Team, TeamMember


async def get_user_accessible_team_ids(db: AsyncSession | None, user_id: str | None) -> set[str]:
    """Return all `Team.id`s where `user_id` is owner or active member."""
    if db is None or not user_id:
        return set()
    owned = set((await db.scalars(select(Team.id).where(Team.owner_id == user_id))).all())
    joined = set((await db.scalars(select(TeamMember.team_id).where(TeamMember.user_id == user_id))).all())
    return owned | joined
