from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.core.security import encrypt_token
from app.database.session import get_db
from app.integrations.gemini_rag import generate_gemini_reply
from app.models.smm import (
    Analytics,
    AutonomousPost,
    BrandProfile,
    BusinessSchedule,
    CollectionMedia,
    Content,
    GenerationJob,
    MediaAsset,
    PipelineRun,
    PlatformIntegration,
    PublishAttempt,
    ScheduledPost,
    SocialAccount,
)
from app.modules.social_media.services.analytics_service import sync_social_analytics
from app.modules.social_media.services.publishing_service import publish_scheduled_post
from app.modules.social_media.services.smm_auth import SUPPORTED_SMM_PLATFORMS, get_smm_context

router = APIRouter(tags=["SMM Publishing, Scheduler, AI & Analytics"])

SUPPORTED_PLATFORMS = set(SUPPORTED_SMM_PLATFORMS)


def _to_dict(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    excl = exclude or set()
    out: dict[str, Any] = {}
    for col in obj.__table__.columns:
        if col.name in excl:
            continue
        val = getattr(obj, col.name)
        if hasattr(val, "isoformat"):
            val = val.isoformat()
        elif val is not None and type(val).__name__ == "Decimal":
            val = float(val)
        out[col.name] = val
    return out


# ---------------- Social Accounts ----------------


@router.get("/social-accounts")
@router.get("/social-accounts/")
@router.get("/social/accounts")
@router.get("/social/accounts/")
def list_social_accounts(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = (
        db.query(SocialAccount)
        .filter(SocialAccount.organization_id == org_id, func.lower(SocialAccount.platform).in_(SUPPORTED_SMM_PLATFORMS))
        .order_by(desc(SocialAccount.created_at))
        .all()
    )
    return [_to_dict(r, exclude={"access_token", "refresh_token"}) for r in rows]


@router.post("/social-accounts")
@router.post("/social-accounts/")
@router.post("/social/accounts")
@router.post("/social/accounts/")
def connect_social_account(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    platform = (payload.get("platform") or "").lower().strip()
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=400, detail="Supported platforms: instagram, facebook, youtube")
    raw_token = payload.get("access_token") or payload.get("accessToken") or ""
    if not raw_token:
        raise HTTPException(status_code=400, detail="access_token is required")
    raw_refresh = payload.get("refresh_token") or payload.get("refreshToken")
    acc = SocialAccount(
        organization_id=org_id,
        platform=platform,
        account_name=payload.get("account_name") or payload.get("accountName") or f"{platform.title()} Account",
        account_id=str(payload.get("account_id") or payload.get("accountId") or ""),
        profile_url=payload.get("profile_url") or payload.get("profileUrl"),
        access_token=encrypt_token(raw_token),
        refresh_token=encrypt_token(raw_refresh) if raw_refresh else None,
        is_connected=True,
        brand_profile_id=payload.get("brand_profile_id"),
        meta_info=payload.get("meta_info"),
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return _to_dict(acc, exclude={"access_token", "refresh_token"})


@router.put("/social-accounts/{acc_id}")
@router.patch("/social-accounts/{acc_id}")
@router.put("/social/accounts/{acc_id}")
@router.patch("/social/accounts/{acc_id}")
def update_social_account(
    acc_id: int,
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    acc = db.query(SocialAccount).filter(SocialAccount.id == acc_id, SocialAccount.organization_id == org_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Social account not found")
    for field in ["account_name", "account_id", "profile_url", "is_connected", "brand_profile_id", "meta_info"]:
        if field in payload:
            setattr(acc, field, payload[field])
    if payload.get("access_token"):
        acc.access_token = encrypt_token(payload["access_token"])
    if payload.get("refresh_token"):
        acc.refresh_token = encrypt_token(payload["refresh_token"])
    db.commit()
    db.refresh(acc)
    return _to_dict(acc, exclude={"access_token", "refresh_token"})


@router.delete("/social-accounts/{acc_id}")
@router.delete("/social/accounts/{acc_id}")
def delete_social_account(acc_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    acc = db.query(SocialAccount).filter(SocialAccount.id == acc_id, SocialAccount.organization_id == org_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Social account not found")
    db.delete(acc)
    db.commit()
    return {"success": True}


# ---------------- Integrations ----------------


@router.get("/integrations")
def list_platform_integrations(db: Session = Depends(get_db)):
    rows = db.query(PlatformIntegration).all()
    return [
        _to_dict(r, exclude={"client_secret_encrypted", "api_key_encrypted", "api_secret_encrypted"})
        for r in rows
    ]


# ---------------- Scheduler & Calendar ----------------


@router.get("/scheduler/optimal-slots")
def get_optimal_slots(
    platform: str = Query("instagram"),
    count: int = Query(4, ge=1, le=12),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    plat_meta = [
        ("instagram", "Instagram", "#E1306C"),
        ("facebook", "Facebook", "#1877F2"),
        ("youtube", "YouTube", "#FF0000"),
    ]
    channels = []
    now = datetime.now(timezone.utc)
    for key, label, color in plat_meta:
        acc = (
            db.query(SocialAccount)
            .filter(SocialAccount.organization_id == org_id, SocialAccount.platform == key, SocialAccount.is_connected == True)
            .first()
        )
        armed = (
            db.query(ScheduledPost)
            .filter(
                ScheduledPost.organization_id == org_id,
                ScheduledPost.platform == key,
                ScheduledPost.status == "scheduled",
                ScheduledPost.scheduled_time >= now,
            )
            .order_by(ScheduledPost.scheduled_time)
            .first()
        )
        past_published = (
            db.query(ScheduledPost)
            .filter(
                ScheduledPost.organization_id == org_id,
                ScheduledPost.platform == key,
                ScheduledPost.status == "published",
                ScheduledPost.published_time != None,
            )
            .order_by(desc(ScheduledPost.published_time))
            .limit(20)
            .all()
        )
        if past_published:
            hours = sorted({p.published_time.strftime("%H:%M") for p in past_published})[:count]
            badge = "Engagement History"
        else:
            hours = ["09:30", "13:00", "18:30", "20:00"][:count]
            badge = "Estimated Window"
        channels.append(
            {
                "platform": key,
                "channel": label,
                "color": color,
                "is_connected": bool(acc),
                "account_name": acc.account_name if acc else None,
                "badge": badge,
                "has_scheduled": bool(armed),
                "armed_post": (
                    {
                        "id": armed.id,
                        "title": armed.title or (armed.caption or "")[:40] or f"Scheduled {label} Post",
                        "scheduled_time": armed.scheduled_time.isoformat(),
                    }
                    if armed
                    else None
                ),
                "slots": [{"time": h, "label": f"{h} UTC"} for h in hours],
            }
        )
    req_plat = platform.lower().strip()
    matched = next((c["slots"] for c in channels if c["platform"] == req_plat), channels[0]["slots"])
    return {"platform": req_plat, "count": count, "channels": channels, "slots": matched}


@router.get("/scheduler/calendar")
def get_calendar(
    start: str | None = Query(None),
    end: str | None = Query(None),
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    platform: str | None = Query(None),
    status: str | None = Query(None),
    collection_id: int | None = Query(None),
    brand_id: int | None = Query(None),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    q = db.query(ScheduledPost).filter(
        ScheduledPost.organization_id == org_id,
        func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS),
    )

    s_raw = start or start_date
    e_raw = end or end_date
    if s_raw:
        try:
            s_clean = s_raw.replace("Z", "+00:00")
            s_dt = datetime.fromisoformat(s_clean) if "T" in s_clean else datetime.fromisoformat(f"{s_clean[:10]}T00:00:00+00:00")
            q = q.filter(ScheduledPost.scheduled_time >= s_dt)
        except ValueError:
            pass
    if e_raw:
        try:
            e_clean = e_raw.replace("Z", "+00:00")
            e_dt = datetime.fromisoformat(e_clean) if "T" in e_clean else datetime.fromisoformat(f"{e_clean[:10]}T23:59:59+00:00")
            q = q.filter(ScheduledPost.scheduled_time <= e_dt)
        except ValueError:
            pass
    if platform and platform.lower() != "all":
        q = q.filter(ScheduledPost.platform == platform.lower())
    if status and status.lower() != "all":
        q = q.filter(ScheduledPost.status == status.lower())
    if brand_id is not None:
        brand_acc_ids = [a.id for a in db.query(SocialAccount).filter(SocialAccount.organization_id == org_id, SocialAccount.brand_profile_id == brand_id).all()]
        if brand_acc_ids:
            q = q.filter(ScheduledPost.social_account_id.in_(brand_acc_ids))
        else:
            return []
    if collection_id is not None:
        coll_media_ids = [cm.media_asset_id for cm in db.query(CollectionMedia).filter(CollectionMedia.collection_id == collection_id).all()]
        if coll_media_ids:
            q = q.filter(ScheduledPost.media_asset_id.in_(coll_media_ids))
        else:
            return []

    posts = q.order_by(ScheduledPost.scheduled_time).all()
    acc_map = {a.id: a.account_name for a in db.query(SocialAccount).filter(SocialAccount.organization_id == org_id).all()}
    media_ids = [p.media_asset_id for p in posts if p.media_asset_id]
    media_map = {m.id: m.file_url for m in db.query(MediaAsset).filter(MediaAsset.id.in_(media_ids)).all()} if media_ids else {}

    events: list[dict[str, Any]] = []
    for p in posts:
        raw = _to_dict(p)
        start_iso = p.scheduled_time.replace(tzinfo=timezone.utc).isoformat() if p.scheduled_time else None
        media_url = media_map.get(p.media_asset_id) if p.media_asset_id else None
        acc_name = acc_map.get(p.social_account_id)
        events.append({
            **raw,
            "start": start_iso,
            "media_url": media_url,
            "account_name": acc_name,
            "raw_post": raw,
        })
    return events


@router.get("/scheduler/posts")
def list_scheduled_posts(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    posts = (
        db.query(ScheduledPost)
        .filter(
            ScheduledPost.organization_id == org_id,
            func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS),
        )
        .order_by(desc(ScheduledPost.scheduled_time))
        .limit(200)
        .all()
    )
    return [_to_dict(p) for p in posts]


@router.post("/scheduler/posts")
def create_scheduled_post(
    payload: dict[str, Any],
    publish_now: bool = Query(False),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    sched_raw = payload.get("scheduled_time") or payload.get("scheduledTime")
    sched_dt = (
        datetime.fromisoformat(str(sched_raw).replace("Z", "+00:00"))
        if sched_raw
        else datetime.now(timezone.utc)
    )
    raw_ids = payload.get("social_account_ids") or payload.get("socialAccountIds")
    if isinstance(raw_ids, list) and len(raw_ids) > 0:
        acc_ids = [int(x) for x in raw_ids if x is not None]
    else:
        single_id = payload.get("social_account_id") or payload.get("socialAccountId")
        if not single_id:
            raise HTTPException(status_code=400, detail="social_account_id or social_account_ids is required")
        acc_ids = [int(single_id)]

    accounts = (
        db.query(SocialAccount)
        .filter(SocialAccount.id.in_(acc_ids), SocialAccount.organization_id == org_id)
        .all()
    )
    acc_by_id = {a.id: a for a in accounts}
    if not acc_by_id:
        fallback_plat = (payload.get("platform") or "instagram").lower().strip()
        if fallback_plat not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=400, detail="Supported platforms: instagram, facebook, youtube")
        raise HTTPException(status_code=404, detail="No matching connected social accounts found for this organization")

    created_posts: list[ScheduledPost] = []
    results: list[dict[str, Any]] = []
    req_status = "publishing" if publish_now else (payload.get("status") or "scheduled")

    for aid in acc_ids:
        acc = acc_by_id.get(aid)
        if not acc:
            continue
        plat = (acc.platform or payload.get("platform") or "instagram").lower().strip()
        if plat not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=400, detail="Supported platforms: instagram, facebook, youtube")
        post = ScheduledPost(
            organization_id=org_id,
            user_id=user_id,
            social_account_id=acc.id,
            platform=plat,
            title=payload.get("title"),
            caption=payload.get("caption"),
            hashtags=payload.get("hashtags", []),
            internal_tags=payload.get("internal_tags"),
            media_asset_id=payload.get("media_asset_id") or payload.get("mediaAssetId"),
            content_id=payload.get("content_id") or payload.get("contentId"),
            post_format=payload.get("post_format") or "feed",
            timezone=payload.get("timezone") or "UTC",
            scheduled_time=sched_dt,
            status=req_status,
        )
        db.add(post)
        db.commit()
        db.refresh(post)
        created_posts.append(post)

        if publish_now:
            pub_res = publish_scheduled_post(db, post)
            db.refresh(post)
            results.append({
                "account": {"id": acc.id, "platform": acc.platform, "account_name": acc.account_name},
                "platform": acc.platform,
                "account_name": acc.account_name,
                "status": "published" if pub_res.get("ok") else "failed",
                "result": {"success": bool(pub_res.get("ok")), "status": post.status, "platformPostId": pub_res.get("platformPostId"), "error": pub_res.get("error")},
            })
        else:
            results.append({
                "account": {"id": acc.id, "platform": acc.platform, "account_name": acc.account_name},
                "platform": acc.platform,
                "account_name": acc.account_name,
                "status": post.status,
                "result": _to_dict(post),
            })

    if not created_posts:
        raise HTTPException(status_code=400, detail="No valid social accounts selected")

    primary = _to_dict(created_posts[0])
    primary["publish_metadata"] = {"results": results}
    return primary


@router.put("/scheduler/posts/{post_id}")
@router.patch("/scheduler/posts/{post_id}")
def update_scheduled_post(
    post_id: int,
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    post = db.query(ScheduledPost).filter(ScheduledPost.id == post_id, ScheduledPost.organization_id == org_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Scheduled post not found")
    for field in ["title", "caption", "hashtags", "status", "media_asset_id", "post_format", "timezone"]:
        if field in payload:
            setattr(post, field, payload[field])
    if payload.get("scheduled_time"):
        post.scheduled_time = datetime.fromisoformat(str(payload["scheduled_time"]).replace("Z", "+00:00"))
        if "status" not in payload and (post.status or "").lower() in ("failed", "cancelled"):
            post.status = "scheduled"
            post.error_message = None
    db.commit()
    db.refresh(post)
    return _to_dict(post)


@router.delete("/scheduler/posts/{post_id}")
def delete_scheduled_post(post_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    post = db.query(ScheduledPost).filter(ScheduledPost.id == post_id, ScheduledPost.organization_id == org_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Scheduled post not found")
    db.delete(post)
    db.commit()
    return {"success": True}


# ---------------- Publishing ----------------


@router.post("/publishing/posts/{post_id}/publish")
@router.post("/publishing/publish-now")
def publish_now(
    post_id: int | None = None,
    payload: dict[str, Any] | None = None,
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    platform = (payload.get("platform") or "instagram").lower().strip()
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=400, detail="Supported platforms: instagram, facebook, youtube")
    target_id = post_id or (payload or {}).get("scheduled_post_id") or (payload or {}).get("postId")
    if target_id:
        post = db.query(ScheduledPost).filter(ScheduledPost.id == int(target_id), ScheduledPost.organization_id == org_id).first()
        if not post:
            raise HTTPException(status_code=404, detail="Scheduled post not found")
    else:
        body = payload or {}
        post = ScheduledPost(
            organization_id=org_id,
            user_id=user_id,
            social_account_id=int(body.get("social_account_id") or body.get("socialAccountId")),
            platform=(body.get("platform") or "instagram").lower(),
            title=body.get("title"),
            caption=body.get("caption"),
            hashtags=body.get("hashtags", []),
            media_asset_id=body.get("media_asset_id") or body.get("mediaAssetId"),
            scheduled_time=datetime.now(timezone.utc),
            status="publishing",
        )
        db.add(post)
        db.commit()
        db.refresh(post)

    res = publish_scheduled_post(db, post)
    return {"success": res["ok"], "data": _to_dict(post), "publishResult": res}


@router.get("/publishing/attempts")
def list_publish_attempts(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = (
        db.query(PublishAttempt)
        .join(ScheduledPost, ScheduledPost.id == PublishAttempt.scheduled_post_id)
        .filter(ScheduledPost.organization_id == org_id)
        .order_by(desc(PublishAttempt.created_at))
        .limit(100)
        .all()
    )
    return [_to_dict(r) for r in rows]


# ---------------- AI Studio / Generations ----------------


@router.get("/generations")
def list_generations(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = (
        db.query(GenerationJob)
        .filter(GenerationJob.organization_id == org_id)
        .order_by(desc(GenerationJob.created_at))
        .limit(50)
        .all()
    )
    return [_to_dict(r) for r in rows]


@router.post("/generations/text")
@router.post("/generations/caption")
def generate_smm_text(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    platform = (payload.get("platform") or "instagram").lower().strip()
    if platform not in SUPPORTED_PLATFORMS:
        raise HTTPException(status_code=400, detail="Supported platforms: instagram, facebook, youtube")
    prompt = payload.get("prompt") or payload.get("topic") or "Write an engaging social media post."
    platform = payload.get("platform") or "instagram"
    res = generate_gemini_reply(
        system_prompt=f"You are an expert {platform} social media copywriter. Return engaging, concise copy with relevant hashtags.",
        user_message=prompt,
    )
    job = GenerationJob(
        organization_id=org_id,
        user_id=user_id,
        job_type="text",
        status="completed",
        prompt=prompt,
        model_name=res.get("model"),
        result_data={"text": res.get("text", "")},
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return {"id": job.id, "text": res.get("text", ""), "model": res.get("model")}


@router.get("/generations/gemini/daily-trending-goal")
def daily_trending_goal(ctx: tuple[int, int] = Depends(get_smm_context)):
    res = generate_gemini_reply(
        system_prompt="Return a concise daily trending social media content goal and 3 topic ideas as plain text.",
        user_message=f"Today is {date.today().isoformat()}. Give a practical daily trending social media goal for Instagram, Facebook, and YouTube.",
    )
    return {
        "date": date.today().isoformat(),
        "goal": res.get("text", ""),
        "model": res.get("model"),
    }


# ---------------- Autonomous Pipeline & Automation Logs ----------------


@router.get("/autonomous-pipeline/runs")
@router.get("/pipeline/runs")
def list_pipeline_runs(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = (
        db.query(PipelineRun)
        .filter(PipelineRun.organization_id == org_id)
        .order_by(desc(PipelineRun.created_at))
        .limit(50)
        .all()
    )
    return [_to_dict(r) for r in rows]


@router.get("/autonomous-pipeline/schedules")
@router.get("/pipeline/schedules")
def list_business_schedules(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(BusinessSchedule).filter(BusinessSchedule.organization_id == org_id).all()
    return [_to_dict(r) for r in rows]


@router.post("/autonomous-pipeline/schedules")
@router.post("/pipeline/schedules")
def create_business_schedule(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    raw_bp_id = payload.get("brand_profile_id")
    if raw_bp_id is not None:
        bp = db.query(BrandProfile).filter(BrandProfile.id == int(raw_bp_id), BrandProfile.organization_id == org_id).first()
        if not bp:
            raise HTTPException(status_code=404, detail="Brand profile not found for organization")
        bp_id = bp.id
    else:
        bp = db.query(BrandProfile).filter(BrandProfile.organization_id == org_id).order_by(BrandProfile.id.asc()).first()
        if not bp:
            raise HTTPException(status_code=400, detail="brand_profile_id is required; create a brand profile first")
        bp_id = bp.id
    sched = BusinessSchedule(
        organization_id=org_id,
        brand_profile_id=bp_id,
        generation_time=payload.get("generation_time", "08:00"),
        posting_time=payload.get("posting_time", "10:00"),
        timezone=payload.get("timezone", "UTC"),
        auto_approve=bool(payload.get("auto_approve", True)),
        auto_schedule=bool(payload.get("auto_schedule", True)),
        is_active=bool(payload.get("is_active", True)),
        target_platforms=payload.get("target_platforms", ["instagram"]),
        selected_social_account_ids=payload.get("selected_social_account_ids", []),
    )
    db.add(sched)
    db.commit()
    db.refresh(sched)
    return _to_dict(sched)


@router.get("/automation/logs")
def list_automation_logs(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    runs = (
        db.query(PipelineRun)
        .filter(PipelineRun.organization_id == org_id)
        .order_by(desc(PipelineRun.created_at))
        .limit(30)
        .all()
    )
    auto_posts = (
        db.query(AutonomousPost)
        .filter(AutonomousPost.organization_id == org_id)
        .order_by(desc(AutonomousPost.created_at))
        .limit(30)
        .all()
    )
    return [_to_dict(r) for r in runs]


# ---------------- Analytics ----------------


@router.get("/analytics/dashboard")
@router.get("/analytics/overview")
@router.get("/analytics/overview/{brand_id}")
def smm_analytics_dashboard(
    brand_id: int | None = None,
    period: str = Query("30d"),
    platform: str | None = Query(None),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    p_low = (period or "30d").lower()
    now = datetime.now(timezone.utc)
    if p_low == "all":
        start_dt = datetime(2020, 1, 1, tzinfo=timezone.utc)
    else:
        days = 1 if p_low == "24h" else (7 if p_low == "7d" else (90 if p_low == "90d" else 30))
        start_dt = now - timedelta(days=days)
    start_date = start_dt.date()

    acc_q = db.query(SocialAccount).filter(
        SocialAccount.organization_id == org_id,
        func.lower(SocialAccount.platform).in_(SUPPORTED_SMM_PLATFORMS),
    )
    if brand_id is not None:
        acc_q = acc_q.filter(SocialAccount.brand_profile_id == brand_id)
    if platform and platform.lower() != "all":
        acc_q = acc_q.filter(SocialAccount.platform == platform.lower())
    accounts = acc_q.all()
    acc_ids = [a.id for a in accounts]

    rows = (
        db.query(Analytics)
        .filter(Analytics.social_account_id.in_(acc_ids), Analytics.date >= start_date)
        .order_by(Analytics.date)
        .all()
        if acc_ids
        else []
    )

    post_q = db.query(ScheduledPost).filter(
        ScheduledPost.organization_id == org_id,
        ScheduledPost.created_at >= start_dt,
        func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS),
    )
    if brand_id is not None and acc_ids:
        post_q = post_q.filter(ScheduledPost.social_account_id.in_(acc_ids))
    elif brand_id is not None:
        post_q = post_q.filter(ScheduledPost.id == -1)
    if platform and platform.lower() != "all":
        post_q = post_q.filter(ScheduledPost.platform == platform.lower())
    all_posts = post_q.all()

    posts_scheduled = sum(1 for p in all_posts if (p.status or "").lower() == "scheduled")
    posts_published = sum(1 for p in all_posts if (p.status or "").lower() == "published")
    posts_failed = sum(1 for p in all_posts if (p.status or "").lower() == "failed")
    total_content = db.query(func.count(Content.id)).filter(Content.organization_id == org_id).scalar() or 0
    posts_draft = db.query(func.count(Content.id)).filter(Content.organization_id == org_id, Content.status.in_(["draft", "DRAFT"])).scalar() or 0
    posts_pending = db.query(func.count(Content.id)).filter(Content.organization_id == org_id, Content.status.in_(["pending_approval", "PENDING_APPROVAL"])).scalar() or 0

    impressions = sum(int(r.impressions or 0) for r in rows)
    reach = sum(int(r.reach or 0) for r in rows)
    views = sum(int(r.views or 0) for r in rows)
    engagements = sum(int(r.engagements or 0) for r in rows)
    likes = sum(int(r.likes or 0) for r in rows)
    comments = sum(int(r.comments or 0) for r in rows)
    shares = sum(int(r.shares or 0) for r in rows)
    clicks = sum(int(r.clicks or 0) for r in rows)
    attempted = posts_published + posts_failed
    pub_rate = round((posts_published / attempted) * 100, 1) if attempted > 0 else 0.0
    eng_base = impressions if impressions > 0 else reach
    eng_rate = round((engagements / eng_base) * 100, 2) if eng_base > 0 else 0.0

    total_posts_for_pct = max(1, len(all_posts))
    platform_breakdown: list[dict[str, Any]] = []
    for plat in ("instagram", "facebook", "youtube"):
        plat_acc_ids = {a.id for a in accounts if (a.platform or "").lower() == plat}
        plat_rows = [r for r in rows if r.social_account_id in plat_acc_ids]
        plat_posts = [p for p in all_posts if (p.platform or "").lower() == plat]
        if not plat_acc_ids and not plat_posts:
            continue
        platform_breakdown.append({
            "platform": plat,
            "post_count": len(plat_posts),
            "percentage": round((len(plat_posts) / total_posts_for_pct) * 100, 1) if all_posts else 0.0,
            "connected": any(a.is_connected for a in accounts if (a.platform or "").lower() == plat),
            "published": sum(1 for p in plat_posts if (p.status or "").lower() == "published"),
            "scheduled": sum(1 for p in plat_posts if (p.status or "").lower() == "scheduled"),
            "impressions": sum(int(r.impressions or 0) for r in plat_rows),
            "reach": sum(int(r.reach or 0) for r in plat_rows),
            "views": sum(int(r.views or 0) for r in plat_rows),
            "engagements": sum(int(r.engagements or 0) for r in plat_rows),
            "likes": sum(int(r.likes or 0) for r in plat_rows),
            "comments": sum(int(r.comments or 0) for r in plat_rows),
            "shares": sum(int(r.shares or 0) for r in plat_rows),
        })

    format_counts: dict[str, int] = {}
    for p in all_posts:
        fmt = (p.post_format or "feed").lower()
        format_counts[fmt] = format_counts.get(fmt, 0) + 1
    format_breakdown = [
        {"format": fmt, "count": cnt, "percentage": round((cnt / total_posts_for_pct) * 100, 1) if all_posts else 0.0}
        for fmt, cnt in sorted(format_counts.items(), key=lambda x: -x[1])
    ]

    accounts_out = []
    last_synced_at: str | None = None
    for a in accounts:
        meta = a.meta_info if isinstance(a.meta_info, dict) else {}
        ls = meta.get("last_synced_at")
        if ls and (not last_synced_at or str(ls) > last_synced_at):
            last_synced_at = str(ls)
        accounts_out.append({
            "id": a.id,
            "account_name": a.account_name,
            "platform": a.platform,
            "followers_count": meta.get("followers_count"),
            "is_connected": bool(a.is_connected),
            "last_synced_at": ls,
        })

    top_posts = [
        {
            "id": p.id,
            "title": p.title,
            "caption": p.caption,
            "platform": p.platform,
            "published_time": p.published_time.replace(tzinfo=timezone.utc).isoformat() if p.published_time else None,
            "scheduled_time": p.scheduled_time.replace(tzinfo=timezone.utc).isoformat() if p.scheduled_time else None,
            "status": p.status,
        }
        for p in sorted(
            [x for x in all_posts if (x.status or "").lower() == "published"],
            key=lambda x: x.published_time or x.scheduled_time or datetime.min,
            reverse=True,
        )[:5]
    ]

    connected_count = sum(1 for a in accounts if a.is_connected)
    return {
        "period": p_low,
        "start_date": start_date.isoformat(),
        "end_date": now.date().isoformat(),
        "total_posts_created": max(total_content, len(all_posts)),
        "posts_scheduled": posts_scheduled,
        "posts_published": posts_published,
        "posts_failed": posts_failed,
        "posts_draft": posts_draft,
        "posts_pending_approval": posts_pending,
        "publication_success_rate": pub_rate,
        "success_rate_formula": "Published / (Published + Failed) × 100",
        "total_reach": reach,
        "total_impressions": impressions,
        "total_views": views,
        "total_engagements": engagements,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "clicks": clicks,
        "engagement_rate": eng_rate,
        "engagement_rate_formula": "(Engagements / Impressions) × 100",
        "totalImpressions": impressions,
        "totalReach": reach,
        "totalEngagements": engagements,
        "publishedPosts": posts_published,
        "connected_accounts": connected_count,
        "connected_accounts_count": connected_count,
        "is_live_data": connected_count > 0 and len(rows) > 0,
        "status_message": None if connected_count > 0 else "Connect a social account to sync live platform analytics.",
        "last_synced_at": last_synced_at,
        "platform_breakdown": platform_breakdown,
        "format_breakdown": format_breakdown,
        "accounts": accounts_out,
        "top_posts": top_posts,
        "daily": [_to_dict(r) for r in rows],
    }


@router.post("/analytics/sync")
def trigger_analytics_sync(
    brand_id: int | None = Query(None),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    return sync_social_analytics(db, org_id, brand_id=brand_id)


@router.post("/analytics/post-publish-sync")
def trigger_post_publish_sync(
    payload: dict[str, Any] | None = None,
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    bid = (payload or {}).get("brand_id")
    return sync_social_analytics(db, org_id, brand_id=int(bid) if bid is not None else None)
