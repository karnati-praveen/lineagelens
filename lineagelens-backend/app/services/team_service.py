from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.team import TeamMemberStats


async def ensure_seat_available(session: AsyncSession, settings: Any) -> None:
    """Enforce the licensed seat cap (``entitlement.seats``) before adding a user.

    Only a *valid signed license* with a non-zero seat count imposes a cap
    (0 == unlimited). The unlicensed free default carries ``seats=1`` as a
    marketing figure but is not enforced here: self-hosted team mode without a
    license has always allowed multiple users, and silently locking an
    unlicensed installation out of inviting anyone would be a regression.
    Seats are counted instance-wide (active accounts), because a license is
    issued per installation, not per workspace.
    """
    entitlement = settings.entitlement
    if not entitlement.licensed or entitlement.seats <= 0:
        return
    from app.db.models import UserAccount  # local import: avoid circular import

    active = await session.scalar(
        select(func.count()).select_from(UserAccount).where(UserAccount.is_active.is_(True))
    )
    if (active or 0) >= entitlement.seats:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"Licensed seat limit reached ({entitlement.seats} seats). Deactivate a user or upgrade the license.",
        )


def build_team_member_stats(
    users: list[Any],
    record_counts: dict[str, int],
    net_added_lines_by_user: dict[str, int] | None = None,
) -> list[TeamMemberStats]:
    if net_added_lines_by_user is None:
        net_added_lines_by_user = {}
    members: list[TeamMemberStats] = []

    for user in users:
        user_id = str(getattr(user, "id", ""))
        created_at = getattr(user, "created_at", None)
        joined_at_iso = created_at.isoformat() if hasattr(created_at, "isoformat") else None

        members.append(
            TeamMemberStats(
                id=user_id,
                username=str(getattr(user, "username", "")),
                role=getattr(user, "role", None) or "member",
                record_count=int(record_counts.get(user_id, 0)),
                net_added_lines=int((net_added_lines_by_user or {}).get(user_id, 0)),
                joined_at_iso=joined_at_iso,
            )
        )

    return members