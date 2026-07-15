"""
Payments — simplified to a single product: the All-Access Pass.

Per-category pricing and the coin wallet were dropped once we realized
they were redundant: if the Pass already unlocks everything, there's no
reason for a cheaper single-category option to exist alongside it, and
having only one clear product is also better for retention (no
"which option do I pick" friction). 
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from ..database import get_session
from ..auth import require_user
from ..models import User, Unlock, UnlockSource, UnlockDuration, AdWatch

router = APIRouter(prefix="/access", tags=["access"])

DURATION_TO_TIMEDELTA = {
    UnlockDuration.day: timedelta(days=1),
    UnlockDuration.week: timedelta(weeks=1),
    UnlockDuration.month: timedelta(days=30),
    UnlockDuration.year: timedelta(days=365),
}

ALL_ACCESS_PRICES_KES = {
    UnlockDuration.week: 299,
    UnlockDuration.month: 499,
    UnlockDuration.year: 5999,
}

# Ad reward: 3 ads/day, 24h cooldown, 24h fallback resets to hourly if abused —
# 15 total ad-watches (3/day x 5 days) grants one free 24-hour All-Access unlock.
AD_REWARD_MAX_PER_DAY = 3
AD_REWARD_COOLDOWN_HOURS = 24
ADS_NEEDED_FOR_FREE_DAY = 15


@router.get("/status")
def get_access_status(user: User = Depends(require_user), session: Session = Depends(get_session)):
    now = datetime.now(timezone.utc)
    active = session.exec(
        select(Unlock).where(Unlock.user_id == user.id, Unlock.expires_at > now)
        .order_by(Unlock.expires_at.desc())
    ).first()
    return {
        "has_access": active is not None,
        "expires_at": active.expires_at if active else None,
        "source": active.source if active else None,
    }


class PurchaseAllAccessRequest(BaseModel):
    duration: Literal[UnlockDuration.week, UnlockDuration.month, UnlockDuration.year]
    kes_paid: float  # comes from the real payment provider receipt in production
    sandbox: bool = True  # trust the client for now — see Phase 7 note in README


@router.post("/purchase")
def purchase_all_access(
    req: PurchaseAllAccessRequest,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    expected_price = ALL_ACCESS_PRICES_KES[req.duration]
    if not req.sandbox and req.kes_paid < expected_price:
        raise HTTPException(400, f"Expected {expected_price} KES for this duration")

    unlock = Unlock(
        user_id=user.id,
        source=UnlockSource.all_access_purchase,
        duration=req.duration,
        price_paid_kes=req.kes_paid,
        expires_at=datetime.now(timezone.utc) + DURATION_TO_TIMEDELTA[req.duration],
    )
    session.add(unlock)
    session.commit()
    return {"unlocked_until": unlock.expires_at}


@router.post("/watch-ad")
def watch_ad(user: User = Depends(require_user), session: Session = Depends(get_session)):
    """
    Logs one ad watch. Once 15 uncounted watches have accumulated (3/day
    for 5 days at the daily cap), grants a free 24-hour All-Access unlock
    and marks those watches as spent.
    """
    since = datetime.now(timezone.utc) - timedelta(hours=AD_REWARD_COOLDOWN_HOURS)
    today_count = session.exec(
        select(AdWatch).where(AdWatch.user_id == user.id, AdWatch.watched_at > since)
    ).all()
    if len(today_count) >= AD_REWARD_MAX_PER_DAY:
        raise HTTPException(429, f"Ad reward limit reached — resets {AD_REWARD_COOLDOWN_HOURS}h after your first ad today")

    session.add(AdWatch(user_id=user.id))
    session.commit()

    uncounted = session.exec(
        select(AdWatch).where(AdWatch.user_id == user.id, AdWatch.counted_toward_reward == False)  # noqa: E712
        .order_by(AdWatch.watched_at)
    ).all()

    if len(uncounted) >= ADS_NEEDED_FOR_FREE_DAY:
        for watch in uncounted[:ADS_NEEDED_FOR_FREE_DAY]:
            watch.counted_toward_reward = True
            session.add(watch)

        unlock = Unlock(
            user_id=user.id,
            source=UnlockSource.ad_reward,
            duration=UnlockDuration.day,
            expires_at=datetime.now(timezone.utc) + DURATION_TO_TIMEDELTA[UnlockDuration.day],
        )
        session.add(unlock)
        session.commit()
        return {"reward_granted": True, "unlocked_until": unlock.expires_at, "ads_progress": 0}

    session.commit()
    return {"reward_granted": False, "ads_progress": len(uncounted), "ads_needed": ADS_NEEDED_FOR_FREE_DAY}
