from datetime import date, datetime, timezone
from typing import Any

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config.settings import settings
from app.core.security import decrypt_token
from app.models.smm import Analytics, SocialAccount
from app.modules.social_media.services.smm_auth import SUPPORTED_SMM_PLATFORMS


def _graph_base() -> str:
    return f"https://graph.facebook.com/{(settings.META_GRAPH_VERSION or 'v23.0').strip()}"


def sync_social_analytics(
    db: Session,
    organization_id: int,
    brand_id: int | None = None,
) -> dict[str, Any]:
    q = db.query(SocialAccount).filter(
        SocialAccount.organization_id == organization_id,
        SocialAccount.is_connected == True,
        func.lower(SocialAccount.platform).in_(SUPPORTED_SMM_PLATFORMS),
    )
    if brand_id is not None:
        q = q.filter(SocialAccount.brand_profile_id == brand_id)
    accounts = q.all()
    today = date.today()
    now_iso = datetime.now(timezone.utc).isoformat()
    synced = 0
    errors: list[str] = []
    totals = {"impressions": 0, "reach": 0, "views": 0, "likes": 0, "comments": 0, "shares": 0, "engagements": 0}

    with httpx.Client(timeout=15.0) as client:
        for acc in accounts:
            try:
                token = decrypt_token(acc.access_token)
            except Exception as exc:
                errors.append(f"{acc.platform}:{acc.account_name}: {exc}")
                continue
            if not token:
                continue

            impressions = 0
            reach = 0
            views = 0
            likes = 0
            comments = 0
            shares = 0
            followers_count: int | None = None
            plat = (acc.platform or "").lower()

            try:
                if plat == "instagram":
                    r = client.get(
                        f"{_graph_base()}/{acc.account_id}/insights",
                        params={"metric": "impressions,reach", "period": "day", "access_token": token},
                    )
                    if r.status_code == 200:
                        for item in r.json().get("data", []):
                            vals = item.get("values", [])
                            val = vals[-1].get("value", 0) if vals else 0
                            if item.get("name") == "impressions":
                                impressions = int(val or 0)
                            elif item.get("name") == "reach":
                                reach = int(val or 0)

                    prof = client.get(
                        f"{_graph_base()}/{acc.account_id}",
                        params={"fields": "followers_count,media_count", "access_token": token},
                    )
                    if prof.status_code == 200:
                        fc = prof.json().get("followers_count")
                        if fc is not None:
                            followers_count = int(fc)

                    media_r = client.get(
                        f"{_graph_base()}/{acc.account_id}/media",
                        params={"fields": "like_count,comments_count", "limit": 25, "access_token": token},
                    )
                    if media_r.status_code == 200:
                        for m in media_r.json().get("data", []):
                            likes += int(m.get("like_count") or 0)
                            comments += int(m.get("comments_count") or 0)

                elif plat == "facebook":
                    r = client.get(
                        f"{_graph_base()}/{acc.account_id}",
                        params={"fields": "fan_count,followers_count", "access_token": token},
                    )
                    if r.status_code == 200:
                        data = r.json()
                        fc = data.get("followers_count") or data.get("fan_count")
                        if fc is not None:
                            followers_count = int(fc)

                    ins = client.get(
                        f"{_graph_base()}/{acc.account_id}/insights",
                        params={"metric": "page_impressions,page_post_engagements", "period": "day", "access_token": token},
                    )
                    if ins.status_code == 200:
                        for item in ins.json().get("data", []):
                            vals = item.get("values", [])
                            val = vals[-1].get("value", 0) if vals else 0
                            if item.get("name") == "page_impressions":
                                impressions = int(val or 0)

                    posts_r = client.get(
                        f"{_graph_base()}/{acc.account_id}/posts",
                        params={"fields": "likes.summary(true),comments.summary(true),shares", "limit": 25, "access_token": token},
                    )
                    if posts_r.status_code == 200:
                        for p in posts_r.json().get("data", []):
                            likes += int((p.get("likes") or {}).get("summary", {}).get("total_count") or 0)
                            comments += int((p.get("comments") or {}).get("summary", {}).get("total_count") or 0)
                            shares += int((p.get("shares") or {}).get("count") or 0)

                elif plat == "youtube":
                    ch_r = client.get(
                        "https://www.googleapis.com/youtube/v3/channels",
                        params={"part": "statistics", "mine": "true"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if ch_r.status_code == 200:
                        items = ch_r.json().get("items") or []
                        if items:
                            st = items[0].get("statistics") or {}
                            followers_count = int(st.get("subscriberCount") or 0)
                            views = int(st.get("viewCount") or 0)
                            impressions = views
            except Exception as exc:
                errors.append(f"{acc.platform}:{acc.account_name}: {exc}")

            engagements = likes + comments + shares
            base = impressions if impressions > 0 else reach
            eng_rate = round((engagements / base) * 100, 2) if base > 0 else 0.0

            meta = dict(acc.meta_info) if isinstance(acc.meta_info, dict) else {}
            if followers_count is not None:
                meta["followers_count"] = followers_count
            meta["last_synced_at"] = now_iso
            acc.meta_info = meta
            flag_modified(acc, "meta_info")

            existing = (
                db.query(Analytics)
                .filter(Analytics.social_account_id == acc.id, Analytics.date == today)
                .first()
            )
            if existing:
                existing.impressions = impressions or existing.impressions
                existing.reach = reach or existing.reach
                existing.views = views or existing.views
                existing.likes = likes or existing.likes
                existing.comments = comments or existing.comments
                existing.shares = shares or existing.shares
                existing.engagements = engagements or existing.engagements
                existing.engagement_rate = eng_rate or existing.engagement_rate
            else:
                db.add(
                    Analytics(
                        social_account_id=acc.id,
                        date=today,
                        impressions=impressions,
                        reach=reach,
                        views=views,
                        likes=likes,
                        comments=comments,
                        shares=shares,
                        engagements=engagements,
                        engagement_rate=eng_rate,
                    )
                )

            totals["impressions"] += impressions
            totals["reach"] += reach
            totals["views"] += views
            totals["likes"] += likes
            totals["comments"] += comments
            totals["shares"] += shares
            totals["engagements"] += engagements
            synced += 1

    db.commit()
    return {
        "accounts_synced": synced,
        "total_connected": len(accounts),
        "syncedAccounts": synced,
        "metrics_snapshot": totals,
        "errors": errors,
    }
