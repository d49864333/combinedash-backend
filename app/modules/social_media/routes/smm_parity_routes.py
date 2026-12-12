import base64
import hashlib
import hmac
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.deps import AuthContext, require_roles
from app.core.redis_client import is_redis_ready
from app.core.security import decrypt_token, encrypt_token, hash_password
from app.database.session import check_db_health, get_db
from app.integrations.gemini_rag import generate_gemini_reply, get_genai_client, qdrant_status
from app.models.core_ar import SystemSetting
from app.models.smm import (
    Analytics,
    Approval,
    AutonomousPost,
    BrandProfile,
    BusinessSchedule,
    Collection,
    CollectionMedia,
    Content,
    GenerationJob,
    MediaAsset,
    MediaCategory,
    PipelineRun,
    PlatformIntegration,
    QualityReport,
    ScheduledPost,
    SmmAuditLog,
    SmmCampaign,
    SmmNotification,
    SmmOrganization,
    SmmSubscription,
    SmmUser,
    SmmUserOrganization,
    SocialAccount,
)
from app.modules.social_media.services.publishing_service import publish_scheduled_post
from app.modules.social_media.services.smm_auth import SUPPORTED_SMM_PLATFORMS, get_smm_context

router = APIRouter(tags=["SMM Frontend Parity"])


def _d(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    excl = exclude or set()
    out: dict[str, Any] = {}
    for col in obj.__mapper__.column_attrs:
        name = col.columns[0].name
        if name in excl:
            continue
        val = getattr(obj, col.key, None)
        if hasattr(val, "isoformat"):
            val = val.isoformat()
        elif val is not None and type(val).__name__ == "Decimal":
            val = float(val)
        out[name] = val
    return out


# ---------------- Organizations, Users, Subscriptions, Notifications ----------------


@router.get("/organizations/current")
def current_smm_org(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    org = db.query(SmmOrganization).filter(SmmOrganization.id == org_id).first()
    return _d(org) if org else None


@router.get("/users")
@router.get("/users/")
def list_smm_users(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(SmmUser).filter(SmmUser.organization_id == org_id).all()
    return [_d(u, exclude={"hashed_password"}) for u in rows]


@router.get("/subscriptions/current")
def current_smm_sub(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    sub = db.query(SmmSubscription).filter(SmmSubscription.organization_id == org_id).first()
    return _d(sub) if sub else None


@router.get("/notifications/unread-count")
def smm_unread_notifications(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    cnt = db.query(func.count(SmmNotification.id)).filter(SmmNotification.organization_id == org_id, SmmNotification.is_read == False).scalar() or 0
    return {"count": cnt}


@router.post("/notifications/{notif_id}/read")
def smm_read_notification(notif_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    n = db.query(SmmNotification).filter(SmmNotification.id == notif_id, SmmNotification.organization_id == org_id).first()
    if n:
        n.is_read = True
        n.read_at = datetime.now(timezone.utc)
        db.commit()
    return {"success": True}


@router.post("/notifications/read-all")
def smm_read_all_notifications(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    db.query(SmmNotification).filter(SmmNotification.organization_id == org_id).update({"is_read": True, "read_at": datetime.now(timezone.utc)})
    db.commit()
    return {"success": True}


# ---------------- AI Studio / Gemini Endpoints ----------------


@router.get("/generations/ai/health")
@router.get("/generations/gemini/status")
def gemini_health():
    return {"status": "healthy" if settings.GEMINI_API_KEY else "unconfigured", "model": settings.GEMINI_MODEL}


@router.post("/generations/gemini/text")
@router.post("/generations/gemini/auto-prompt")
def gemini_text_or_prompt(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    platform = payload.get("platform", "instagram")
    prompt = payload.get("prompt") or payload.get("topic") or f"Create a creative {platform} post prompt and caption."
    res = generate_gemini_reply(
        system_prompt=f"You are an expert {platform} social media strategist.",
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
    return {"text": res.get("text", ""), "prompt": res.get("text", ""), "model": res.get("model")}


@router.post("/generations/gemini/full-bundle")
def gemini_full_bundle(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    platform = payload.get("platform", "instagram")
    topic = payload.get("prompt") or payload.get("topic") or "Brand spotlight post"
    res = generate_gemini_reply(
        system_prompt=(
            f"Generate a complete {platform} post bundle as JSON with keys: "
            "title (string), caption (string), description (string), hashtags (array of strings)."
        ),
        user_message=topic,
        json_mode=True,
    )
    import json
    try:
        parsed = json.loads(res.get("text", "{}"))
    except Exception:
        parsed = {"title": topic[:80], "caption": res.get("text", ""), "description": "", "hashtags": []}
    job = GenerationJob(
        organization_id=org_id,
        user_id=user_id,
        job_type="bundle",
        status="completed",
        prompt=topic,
        model_name=res.get("model"),
        result_data=parsed,
    )
    db.add(job)
    db.commit()
    return parsed


@router.get("/generations/history/{job_id}")
@router.get("/generations/jobs/{job_id}")
def get_generation_job(job_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    job = db.query(GenerationJob).filter(GenerationJob.id == job_id, GenerationJob.organization_id == org_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Generation job not found")
    return _d(job)


# ---------------- Social Accounts Extended ----------------


@router.get("/social-accounts/supported-platforms")
def supported_platforms():
    return [
        {"id": "instagram", "name": "Instagram", "enabled": True},
        {"id": "facebook", "name": "Facebook", "enabled": True},
        {"id": "youtube", "name": "YouTube", "enabled": True},
    ]


def _discover_social_account(
    platform: str,
    token: str,
    provided_account_id: str | None = None,
    provided_account_name: str | None = None,
    provided_page_id: str | None = None,
) -> dict[str, Any]:
    """Validate token against Meta/Google API and discover account ID, name, and profile URL."""
    ver = (settings.META_GRAPH_VERSION or "v23.0").strip()
    plat = platform.lower().strip()
    with httpx.Client(timeout=15.0) as client:
        if plat == "instagram":
            # 1) Try Facebook Login Graph API (/me/accounts -> instagram_business_account)
            fb_pages = client.get(
                f"https://graph.facebook.com/{ver}/me/accounts",
                params={
                    "fields": "id,name,access_token,instagram_business_account{id,username,name,profile_picture_url}",
                    "access_token": token,
                },
            )
            if fb_pages.status_code == 200:
                pages = fb_pages.json().get("data") or []
                for pg in pages:
                    if provided_page_id and str(pg.get("id")) != str(provided_page_id):
                        continue
                    ig = pg.get("instagram_business_account")
                    if ig and (not provided_account_id or str(ig.get("id")) == str(provided_account_id)):
                        return {
                            "account_id": str(ig["id"]),
                            "account_name": ig.get("username") or ig.get("name") or provided_account_name or "Instagram Account",
                            "profile_url": ig.get("profile_picture_url"),
                            "access_token": pg.get("access_token") or token,
                            "meta_info": {"page_id": str(pg.get("id")), "page_name": pg.get("name"), "username": ig.get("username"), "profile_picture_url": ig.get("profile_picture_url")},
                        }
            # 2) Direct Instagram Graph / Node lookup if user passed an IG Business ID or IG Login token
            if provided_account_id:
                r = client.get(
                    f"https://graph.facebook.com/{ver}/{provided_account_id}",
                    params={"fields": "id,username,name,profile_picture_url", "access_token": token},
                )
                if r.status_code == 200 and r.json().get("id"):
                    d = r.json()
                    return {
                        "account_id": str(d["id"]),
                        "account_name": d.get("username") or d.get("name") or provided_account_name or "Instagram Account",
                        "profile_url": d.get("profile_picture_url"),
                        "access_token": token,
                        "meta_info": {"username": d.get("username"), "profile_picture_url": d.get("profile_picture_url")},
                    }
            # 3) Try Instagram Login API (graph.instagram.com/me)
            ig_me = client.get(
                "https://graph.instagram.com/me",
                params={"fields": "id,username,name,account_type,profile_picture_url", "access_token": token},
            )
            if ig_me.status_code == 200 and ig_me.json().get("id"):
                d = ig_me.json()
                return {
                    "account_id": str(d["id"]),
                    "account_name": d.get("username") or d.get("name") or provided_account_name or "Instagram Account",
                    "profile_url": d.get("profile_picture_url"),
                    "access_token": token,
                    "meta_info": {"username": d.get("username"), "account_type": d.get("account_type"), "profile_picture_url": d.get("profile_picture_url")},
                }
            # Extract clearest Meta error message
            err_msg = None
            for resp in (fb_pages, ig_me):
                try:
                    err_msg = (resp.json().get("error") or {}).get("message")
                    if err_msg:
                        break
                except Exception:
                    pass
            raise HTTPException(
                status_code=400,
                detail=err_msg or "Could not discover an Instagram Business/Creator account from this access token. Ensure the token is valid and linked to an Instagram Professional account.",
            )

        if plat == "facebook":
            fb_pages = client.get(
                f"https://graph.facebook.com/{ver}/me/accounts",
                params={"fields": "id,name,access_token,picture{url}", "access_token": token},
            )
            if fb_pages.status_code == 200:
                pages = fb_pages.json().get("data") or []
                for pg in pages:
                    if not provided_account_id or str(pg.get("id")) == str(provided_account_id):
                        pic = ((pg.get("picture") or {}).get("data") or {}).get("url")
                        return {
                            "account_id": str(pg["id"]),
                            "account_name": pg.get("name") or provided_account_name or "Facebook Page",
                            "profile_url": pic,
                            "access_token": pg.get("access_token") or token,
                            "meta_info": {"page_id": str(pg["id"]), "profile_picture_url": pic},
                        }
            me = client.get(f"https://graph.facebook.com/{ver}/me", params={"fields": "id,name", "access_token": token})
            if me.status_code == 200 and me.json().get("id"):
                d = me.json()
                return {
                    "account_id": str(provided_account_id or d["id"]),
                    "account_name": d.get("name") or provided_account_name or "Facebook Page",
                    "profile_url": None,
                    "access_token": token,
                    "meta_info": {},
                }
            err_msg = (fb_pages.json().get("error") or {}).get("message") if fb_pages.content else None
            raise HTTPException(status_code=400, detail=err_msg or "Invalid Facebook access token")

        if plat == "youtube":
            ch = client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {token}"},
            )
            if ch.status_code == 200 and (ch.json().get("items") or []):
                item = ch.json()["items"][0]
                snip = item.get("snippet") or {}
                thumb = ((snip.get("thumbnails") or {}).get("default") or {}).get("url")
                return {
                    "account_id": str(item["id"]),
                    "account_name": snip.get("title") or provided_account_name or "YouTube Channel",
                    "profile_url": thumb,
                    "access_token": token,
                    "meta_info": {"channel_id": str(item["id"]), "profile_picture_url": thumb},
                }
            if provided_account_id:
                return {
                    "account_id": str(provided_account_id),
                    "account_name": provided_account_name or "YouTube Channel",
                    "profile_url": None,
                    "access_token": token,
                    "meta_info": {},
                }
            raise HTTPException(status_code=400, detail="Invalid YouTube OAuth access token or no channel found")

    raise HTTPException(status_code=400, detail="Unsupported platform")


@router.post("/social-accounts/connect-credentials")
def connect_credentials(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    platform = (payload.get("platform") or "").lower().strip()
    if platform not in {"instagram", "facebook", "youtube"}:
        raise HTTPException(status_code=400, detail="Unsupported platform")
    token = (payload.get("access_token") or payload.get("accessToken") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="access_token is required")
    refresh_tok = (payload.get("refresh_token") or payload.get("refreshToken") or "").strip() or None

    discovered = _discover_social_account(
        platform,
        token,
        provided_account_id=payload.get("account_id") or payload.get("accountId"),
        provided_account_name=payload.get("account_name") or payload.get("accountName"),
        provided_page_id=payload.get("page_id") or payload.get("pageId"),
    )

    acc = (
        db.query(SocialAccount)
        .filter(
            SocialAccount.organization_id == org_id,
            SocialAccount.platform == platform,
            SocialAccount.account_id == discovered["account_id"],
        )
        .first()
    )
    if acc:
        acc.account_name = discovered["account_name"]
        acc.profile_url = discovered["profile_url"] or acc.profile_url
        acc.access_token = encrypt_token(discovered["access_token"])
        if refresh_tok:
            acc.refresh_token = encrypt_token(refresh_tok)
        acc.is_connected = True
        acc.meta_info = {**(acc.meta_info or {}), **(discovered.get("meta_info") or {})}
        if payload.get("brand_profile_id") is not None:
            acc.brand_profile_id = payload.get("brand_profile_id")
    else:
        acc = SocialAccount(
            organization_id=org_id,
            platform=platform,
            account_name=discovered["account_name"],
            account_id=discovered["account_id"],
            profile_url=discovered["profile_url"],
            access_token=encrypt_token(discovered["access_token"]),
            refresh_token=encrypt_token(refresh_tok) if refresh_tok else None,
            is_connected=True,
            brand_profile_id=payload.get("brand_profile_id"),
            meta_info=discovered.get("meta_info") or {},
        )
        db.add(acc)
    db.commit()
    db.refresh(acc)
    return _d(acc, exclude={"access_token", "refresh_token"})


@router.post("/social-accounts/{acc_id}/verify")
def verify_social_account(acc_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    acc = db.query(SocialAccount).filter(SocialAccount.id == acc_id, SocialAccount.organization_id == org_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Social account not found")
    try:
        tok = decrypt_token(acc.access_token)
    except Exception as exc:
        acc.is_connected = False
        db.commit()
        return {"success": False, "valid": False, "is_connected": False, "requires_reconnection": True, "error": str(exc)}
    if not tok:
        return {"success": False, "valid": False, "is_connected": False, "requires_reconnection": True, "error": "Missing token"}
    try:
        _discover_social_account(acc.platform, tok, provided_account_id=acc.account_id, provided_account_name=acc.account_name)
        acc.is_connected = True
        db.commit()
        return {"success": True, "valid": True, "is_connected": True, "data": _d(acc, exclude={"access_token", "refresh_token"})}
    except HTTPException as exc:
        return {"success": False, "valid": False, "is_connected": False, "requires_reconnection": True, "error": exc.detail}


@router.post("/social-accounts/{acc_id}/refresh")
def refresh_social_account_token(acc_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    acc = db.query(SocialAccount).filter(SocialAccount.id == acc_id, SocialAccount.organization_id == org_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Social account not found")
    try:
        tok = decrypt_token(acc.access_token)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with httpx.Client(timeout=20.0) as client:
        if acc.platform.lower() in ("instagram", "facebook"):
            if not settings.META_APP_ID or not settings.META_APP_SECRET:
                raise HTTPException(status_code=503, detail="Meta App credentials are not configured")
            ver = (settings.META_GRAPH_VERSION or "v23.0").strip()
            r = client.get(
                f"https://graph.facebook.com/{ver}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": settings.META_APP_ID,
                    "client_secret": settings.META_APP_SECRET,
                    "fb_exchange_token": tok,
                },
            )
            data = r.json()
            if r.status_code >= 400 or not data.get("access_token"):
                raise HTTPException(status_code=400, detail=data.get("error", {}).get("message", "Meta token refresh failed; please reconnect account"))
            acc.access_token = encrypt_token(data["access_token"])
            db.commit()
        elif acc.platform.lower() == "youtube":
            if not acc.refresh_token:
                raise HTTPException(status_code=400, detail="No YouTube refresh token stored; please reconnect account")
            rt = decrypt_token(acc.refresh_token)
            cid = settings.YOUTUBE_CLIENT_ID or settings.GOOGLE_CLIENT_ID
            csec = settings.YOUTUBE_CLIENT_SECRET or settings.GOOGLE_CLIENT_SECRET
            if not cid or not csec:
                raise HTTPException(status_code=503, detail="YouTube OAuth credentials are not configured")
            r = client.post(
                "https://oauth2.googleapis.com/token",
                data={"client_id": cid, "client_secret": csec, "refresh_token": rt, "grant_type": "refresh_token"},
            )
            data = r.json()
            if r.status_code >= 400 or not data.get("access_token"):
                raise HTTPException(status_code=400, detail="YouTube token refresh failed; please reconnect account")
            acc.access_token = encrypt_token(data["access_token"])
            db.commit()
    return _d(acc, exclude={"access_token", "refresh_token"})


# ---------------- Publishing & Scheduler Extended ----------------


@router.post("/publishing/publish-now/{post_id}")
@router.post("/scheduler/posts/{post_id}/publish")
@router.post("/scheduler/posts/{post_id}/retry")
def publish_or_retry_post(post_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    post = db.query(ScheduledPost).filter(ScheduledPost.id == post_id, ScheduledPost.organization_id == org_id).first()
    if not post:
        content = db.query(Content).filter(Content.id == post_id, Content.organization_id == org_id).first()
        if not content:
            raise HTTPException(status_code=404, detail="Scheduled post or content not found")
        plats = content.target_platforms if isinstance(content.target_platforms, list) and content.target_platforms else ["instagram"]
        plat = str(plats[0]).lower()
        acc = db.query(SocialAccount).filter(SocialAccount.organization_id == org_id, SocialAccount.is_connected == True, func.lower(SocialAccount.platform) == plat).first()
        if not acc:
            raise HTTPException(status_code=400, detail=f"No connected {plat} account found")
        post = ScheduledPost(
            organization_id=org_id,
            user_id=user_id,
            social_account_id=acc.id,
            content_id=content.id,
            platform=plat,
            title=content.title,
            caption=content.caption,
            hashtags=content.hashtags or [],
            media_asset_id=content.media_asset_id,
            scheduled_time=datetime.now(timezone.utc),
            status="publishing",
        )
        db.add(post)
        db.commit()
        db.refresh(post)
    elif (post.status or "").lower() == "published":
        return {"success": True, "data": _d(post), "publishResult": {"ok": True, "platformPostId": post.platform_post_id, "alreadyPublished": True}}
    res = publish_scheduled_post(db, post)
    return {"success": res["ok"], "data": _d(post), "publishResult": res}


@router.post("/scheduler/posts/{post_id}/cancel")
def cancel_scheduled_post(post_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    post = db.query(ScheduledPost).filter(ScheduledPost.id == post_id, ScheduledPost.organization_id == org_id).first()
    if not post:
        raise HTTPException(status_code=404, detail="Scheduled post not found")
    post.status = "cancelled"
    db.commit()
    return _d(post)


@router.post("/publishing/instant/{platform}/{account_id}")
def publish_instant_platform(
    platform: str,
    account_id: int,
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    post = ScheduledPost(
        organization_id=org_id,
        user_id=user_id,
        social_account_id=account_id,
        platform=platform.lower(),
        title=payload.get("title"),
        caption=payload.get("caption"),
        hashtags=payload.get("hashtags", []),
        media_asset_id=payload.get("media_asset_id"),
        scheduled_time=datetime.now(timezone.utc),
        status="publishing",
    )
    db.add(post)
    db.commit()
    db.refresh(post)
    res = publish_scheduled_post(db, post)
    return {"success": res["ok"], "data": _d(post), "publishResult": res}


# ---------------- Campaigns, Collections, Media Categories, Approvals, Automation ----------------


@router.put("/campaigns/{camp_id}")
@router.patch("/campaigns/{camp_id}")
def update_smm_campaign(camp_id: int, payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    c = db.query(SmmCampaign).filter(SmmCampaign.id == camp_id, SmmCampaign.organization_id == org_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    for f in ["title", "objective", "status", "tags", "brand_profile_id"]:
        if f in payload:
            setattr(c, f, payload[f])
    db.commit()
    return _d(c)


@router.delete("/campaigns/{camp_id}")
def delete_smm_campaign(camp_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    c = db.query(SmmCampaign).filter(SmmCampaign.id == camp_id, SmmCampaign.organization_id == org_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    db.delete(c)
    db.commit()
    return {"success": True}


@router.post("/campaigns/generate-plan")
def generate_campaign_plan(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context)):
    topic = payload.get("objective") or payload.get("title") or "Product launch campaign"
    res = generate_gemini_reply(
        system_prompt="Generate a concise 5-post social media campaign plan with platforms and captions.",
        user_message=topic,
    )
    return {"plan": res.get("text", ""), "model": res.get("model")}


@router.delete("/media-categories/{cat_id}")
def delete_media_category(cat_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    cat = db.query(MediaCategory).filter(MediaCategory.id == cat_id, MediaCategory.organization_id == org_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
    db.delete(cat)
    db.commit()
    return {"success": True}


@router.delete("/collections/{col_id}")
def delete_collection(col_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    col = db.query(Collection).filter(Collection.id == col_id, Collection.organization_id == org_id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")
    db.query(CollectionMedia).filter(CollectionMedia.collection_id == col_id).delete()
    db.delete(col)
    db.commit()
    return {"success": True}


@router.post("/approvals/{approval_id}/review")
def review_approval(approval_id: int, payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    ap = (
        db.query(Approval)
        .join(Content, Approval.content_id == Content.id)
        .filter(Approval.id == approval_id, Content.organization_id == org_id)
        .first()
    )
    if not ap:
        raise HTTPException(status_code=404, detail="Approval not found")
    ap.status = payload.get("status", "approved")
    ap.comment = payload.get("comment")
    ap.reviewer_id = user_id
    ap.reviewed_at = datetime.now(timezone.utc)
    db.commit()
    return _d(ap)


@router.get("/automation/status")
@router.get("/automation/settings")
def automation_status(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    schedules = db.query(BusinessSchedule).filter(BusinessSchedule.organization_id == org_id).all()
    return {"enabled": any(s.is_active for s in schedules), "schedules": [_d(s) for s in schedules]}


@router.get("/automation/jobs")
def automation_jobs(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    runs = db.query(PipelineRun).filter(PipelineRun.organization_id == org_id).order_by(desc(PipelineRun.created_at)).limit(30).all()
    return [_d(r) for r in runs]


@router.post("/pipeline/posts/{post_id}/approve")
def approve_autonomous_post(post_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    p = db.query(AutonomousPost).filter(AutonomousPost.id == post_id, AutonomousPost.organization_id == org_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Autonomous post not found")
    p.status = "approved"
    db.commit()
    return _d(p)


@router.post("/pipeline/posts/{post_id}/reject")
def reject_autonomous_post(post_id: int, payload: dict[str, Any] | None = None, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    p = db.query(AutonomousPost).filter(AutonomousPost.id == post_id, AutonomousPost.organization_id == org_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Autonomous post not found")
    p.status = "rejected"
    p.rejection_reason = (payload or {}).get("reason")
    db.commit()
    return _d(p)


@router.get("/automation/review-queue")
def automation_review_queue(
    status: str | None = Query(None),
    brand_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    q = db.query(AutonomousPost).filter(AutonomousPost.organization_id == org_id)
    if brand_id is not None:
        q = q.filter(AutonomousPost.brand_profile_id == brand_id)
    if status and status.lower() != "all":
        q = q.filter(AutonomousPost.status == status.lower())
    rows = q.order_by(desc(AutonomousPost.created_at)).limit(limit).all()
    return [_d(r) for r in rows]


@router.get("/admin/stats")
@router.get("/superadmin/stats")
def smm_admin_stats(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    d7 = now - timedelta(days=7)
    d30 = now - timedelta(days=30)
    total_superadmins = db.query(func.count(SmmUser.id)).filter(SmmUser.role == "super_admin").scalar() or 0
    total_admins = db.query(func.count(SmmUser.id)).filter(SmmUser.role.in_(["admin", "org_admin"])).scalar() or 0
    total_users = db.query(func.count(SmmUser.id)).scalar() or 0
    active_admins = db.query(func.count(SmmUser.id)).filter(SmmUser.role.in_(["admin", "org_admin", "super_admin"]), SmmUser.is_active == True).scalar() or 0
    inactive_admins = max(0, (total_admins + total_superadmins) - active_admins)
    active_users = db.query(func.count(SmmUser.id)).filter(SmmUser.is_active == True).scalar() or 0
    inactive_users = max(0, total_users - active_users)
    total_orgs = db.query(func.count(SmmOrganization.id)).scalar() or 0
    total_posts = db.query(func.count(ScheduledPost.id)).scalar() or 0
    published = db.query(func.count(ScheduledPost.id)).filter(ScheduledPost.status == "published").scalar() or 0
    pending = db.query(func.count(ScheduledPost.id)).filter(ScheduledPost.status.in_(["pending", "publishing"])).scalar() or 0
    scheduled = db.query(func.count(ScheduledPost.id)).filter(ScheduledPost.status == "scheduled").scalar() or 0
    draft = db.query(func.count(ScheduledPost.id)).filter(ScheduledPost.status == "draft").scalar() or 0
    failed = db.query(func.count(ScheduledPost.id)).filter(ScheduledPost.status == "failed").scalar() or 0
    return {
        "total_superadmins": total_superadmins,
        "total_admins": total_admins,
        "total_users": total_users,
        "active_admins": active_admins,
        "inactive_admins": inactive_admins,
        "active_users": active_users,
        "inactive_users": inactive_users,
        "total_organizations": total_orgs,
        "total_posts": total_posts,
        "total_published_posts": published,
        "total_pending_posts": pending,
        "total_scheduled_posts": scheduled,
        "total_draft_posts": draft,
        "total_failed_posts": failed,
        "total_generation_jobs": db.query(func.count(GenerationJob.id)).scalar() or 0,
        "total_social_accounts": db.query(func.count(SocialAccount.id)).filter(SocialAccount.is_connected == True).scalar() or 0,
        "new_users_last_7_days": db.query(func.count(SmmUser.id)).filter(SmmUser.created_at >= d7).scalar() or 0,
        "new_users_last_30_days": db.query(func.count(SmmUser.id)).filter(SmmUser.created_at >= d30).scalar() or 0,
        "totalUsers": total_users,
        "totalOrganizations": total_orgs,
        "totalBrands": db.query(func.count(BrandProfile.id)).scalar() or 0,
        "totalScheduledPosts": total_posts,
    }


@router.get("/superadmin/admins")
def smm_superadmin_admins(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(SmmUser).filter(SmmUser.role.in_(["super_admin", "admin", "org_admin"])).order_by(desc(SmmUser.created_at)).all()
    return [_d(u, exclude={"hashed_password"}) for u in rows]


@router.get("/admin/businesses")
def smm_admin_businesses(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    orgs = db.query(SmmOrganization).order_by(desc(SmmOrganization.created_at)).all()
    out = []
    for org in orgs:
        d = _d(org)
        d["brandCount"] = db.query(func.count(BrandProfile.id)).filter(BrandProfile.organization_id == org.id).scalar() or 0
        out.append(d)
    return out


@router.post("/admin/businesses", status_code=201)
def smm_create_business(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    slug = (payload.get("slug") or f"{name.lower().replace(' ', '-')}-{int(time.time())}").strip()
    org = SmmOrganization(name=name, slug=slug, description=payload.get("description"), is_active=bool(payload.get("is_active", True)))
    db.add(org)
    db.commit()
    db.refresh(org)
    return _d(org)


@router.put("/admin/businesses/{org_id}")
def smm_update_business(org_id: int, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(SmmOrganization).filter(SmmOrganization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Business not found")
    for k in ("name", "description", "is_active"):
        if k in payload:
            setattr(org, k, payload[k])
    db.commit()
    db.refresh(org)
    return _d(org)


@router.delete("/admin/businesses/{org_id}")
def smm_delete_business(org_id: int, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(SmmOrganization).filter(SmmOrganization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Business not found")
    org.is_active = False
    db.commit()
    return {"deleted": True, "id": org_id}


@router.get("/admin/users")
@router.get("/superadmin/users")
def smm_admin_users(
    limit: int = Query(200, ge=1, le=1000),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    rows = db.query(SmmUser).order_by(desc(SmmUser.created_at)).limit(limit).all()
    return [_d(u, exclude={"hashed_password"}) for u in rows]


@router.post("/superadmin/users", status_code=201)
def smm_create_user(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    email = (payload.get("email") or "").strip().lower()
    password = (payload.get("password") or "").strip()
    if not email or not password:
        raise HTTPException(status_code=400, detail="email and password are required")
    if db.query(SmmUser).filter(SmmUser.email == email).first():
        raise HTTPException(status_code=409, detail="Email already exists")
    org_id = payload.get("organization_id") or (db.query(SmmOrganization).first().id if db.query(SmmOrganization).first() else 1)
    u = SmmUser(
        email=email,
        hashed_password=hash_password(password),
        full_name=payload.get("full_name") or email.split("@")[0],
        role=payload.get("role") or "user",
        is_active=bool(payload.get("is_active", True)),
        organization_id=org_id,
    )
    db.add(u)
    db.flush()
    db.add(SmmUserOrganization(user_id=u.id, organization_id=org_id, role=u.role, is_default=True))
    db.commit()
    db.refresh(u)
    return _d(u, exclude={"hashed_password"})


@router.put("/superadmin/users/{user_id}")
def smm_update_user(user_id: int, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    u = db.query(SmmUser).filter(SmmUser.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    for k in ("full_name", "email", "role", "is_active"):
        if k in payload and payload[k] is not None:
            setattr(u, k, payload[k])
    db.commit()
    db.refresh(u)
    return _d(u, exclude={"hashed_password"})


@router.put("/superadmin/users/{user_id}/role")
@router.put("/admin/users/{user_id}/role")
def smm_update_user_role(user_id: int, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    u = db.query(SmmUser).filter(SmmUser.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    u.role = str(payload.get("role") or u.role)
    db.commit()
    return _d(u, exclude={"hashed_password"})


@router.put("/superadmin/users/{user_id}/status")
@router.put("/admin/users/{user_id}/status")
def smm_update_user_status(user_id: int, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    u = db.query(SmmUser).filter(SmmUser.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    if "is_active" in payload:
        u.is_active = bool(payload["is_active"])
    db.commit()
    return _d(u, exclude={"hashed_password"})


@router.delete("/superadmin/users/{user_id}")
def smm_delete_user(user_id: int, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    u = db.query(SmmUser).filter(SmmUser.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    db.delete(u)
    db.commit()
    return {"deleted": True, "id": user_id}


@router.get("/admin/analytics")
@router.get("/superadmin/analytics")
def smm_superadmin_analytics(
    timeframe: str = Query("30d"),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    days = 7 if timeframe == "7d" else 90 if timeframe == "90d" else 3650 if timeframe == "all" else 30
    since = datetime.now(timezone.utc) - timedelta(days=days)
    posts = (
        db.query(ScheduledPost)
        .filter(ScheduledPost.created_at >= since, func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS))
        .all()
    )
    gen_jobs = db.query(GenerationJob).filter(GenerationJob.created_at >= since).all()
    admin_ids = {u.id for u in db.query(SmmUser).filter(SmmUser.role.in_(["super_admin", "admin", "org_admin"])).all()}
    analytics_rows = db.query(Analytics).filter(Analytics.date >= since.date()).all()
    by_platform: dict[str, int] = {}
    for p in posts:
        plat = (p.platform or "other").lower()
        by_platform[plat] = by_platform.get(plat, 0) + 1
    acc_dist: dict[str, int] = {"instagram": 0, "facebook": 0, "youtube": 0}
    for acc in db.query(SocialAccount).filter(SocialAccount.is_connected == True, func.lower(SocialAccount.platform).in_(SUPPORTED_SMM_PLATFORMS)).all():
        pl = (acc.platform or "").lower()
        if pl in acc_dist:
            acc_dist[pl] += 1
    return {
        "timeframe": timeframe,
        "total_posts": len(posts),
        "published_posts": sum(1 for p in posts if p.status == "published"),
        "scheduled_posts": sum(1 for p in posts if p.status == "scheduled"),
        "failed_posts": sum(1 for p in posts if p.status == "failed"),
        "total_impressions": sum(int(a.impressions or 0) for a in analytics_rows),
        "total_reach": sum(int(a.reach or 0) for a in analytics_rows),
        "total_engagements": sum(int(a.engagements or 0) for a in analytics_rows),
        "total_likes": sum(int(a.likes or 0) for a in analytics_rows),
        "total_comments": sum(int(a.comments or 0) for a in analytics_rows),
        "platform_breakdown": [{"platform": k, "count": v} for k, v in by_platform.items()],
        "platform_distribution": acc_dist,
        "user_summary": {
            "posts_created_by_users": sum(1 for p in posts if p.user_id not in admin_ids),
            "generations_by_users": sum(1 for g in gen_jobs if g.user_id not in admin_ids),
        },
        "admin_summary": {
            "posts_created_by_admins": sum(1 for p in posts if p.user_id in admin_ids),
            "generations_by_admins": sum(1 for g in gen_jobs if g.user_id in admin_ids),
        },
    }


@router.get("/superadmin/controls")
def smm_get_controls(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(SystemSetting).all()
    ctrl = {r.key: r.value for r in rows if (r.key or "").startswith("smm.")}
    return {
        "database": check_db_health(),
        "redis": is_redis_ready(),
        "qdrant": qdrant_status(),
        "controls": ctrl,
    }


@router.put("/superadmin/controls")
def smm_update_controls(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    for k, v in payload.items():
        key = k if str(k).startswith("smm.") else f"smm.{k}"
        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row:
            row.value = v
        else:
            db.add(SystemSetting(key=key, value=v))
    db.commit()
    return {**payload, "updated": True}


@router.get("/superadmin/audit-logs")
def smm_superadmin_audit_logs(limit: int = Query(50, ge=1, le=200), _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(SmmAuditLog).order_by(desc(SmmAuditLog.created_at)).limit(limit).all()
    user_map = {u.id: u.email for u in db.query(SmmUser).all()}
    out = []
    for r in rows:
        d = _d(r)
        d["user_email"] = user_map.get(r.user_id) if r.user_id else None
        out.append(d)
    return out


@router.get("/admin/settings")
def smm_admin_settings(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    return [_d(s) for s in db.query(SystemSetting).all()]


def _platform_dto(r: PlatformIntegration) -> dict[str, Any]:
    d = _d(r, exclude={"client_secret_encrypted", "api_key_encrypted", "api_secret_encrypted"})
    d["has_client_id"] = bool(r.client_id)
    d["has_client_secret"] = bool(r.client_secret_encrypted)
    d["is_configured"] = bool(r.client_id or r.api_key_encrypted)
    return d


@router.get("/admin/integrations/platforms")
def smm_platform_integrations(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(PlatformIntegration).filter(func.lower(PlatformIntegration.platform).in_(SUPPORTED_SMM_PLATFORMS)).all()
    return [_platform_dto(r) for r in rows]


@router.get("/admin/integrations/platforms/{platform}")
def smm_get_platform_integration(platform: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    row = db.query(PlatformIntegration).filter(PlatformIntegration.platform == platform.lower()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Platform integration not found")
    return _platform_dto(row)


@router.put("/admin/integrations/platforms/{platform}")
def smm_update_platform_integration(platform: str, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    plat = platform.lower()
    row = db.query(PlatformIntegration).filter(PlatformIntegration.platform == plat).first()
    if not row:
        row = PlatformIntegration(platform=plat, display_name=plat.title(), is_enabled=True)
        db.add(row)
    for k in ("display_name", "is_enabled", "environment", "client_id", "auth_url", "token_url", "api_base_url", "api_version", "redirect_uri", "scopes", "webhook_url", "config_notes", "extra_settings"):
        if k in payload:
            setattr(row, k, payload[k])
    if payload.get("client_secret"):
        row.client_secret_encrypted = encrypt_token(str(payload["client_secret"]))
    if payload.get("api_key"):
        row.api_key_encrypted = encrypt_token(str(payload["api_key"]))
    if payload.get("api_secret"):
        row.api_secret_encrypted = encrypt_token(str(payload["api_secret"]))
    db.commit()
    db.refresh(row)
    return _platform_dto(row)


@router.post("/admin/integrations/platforms/{platform}/toggle")
def smm_toggle_platform_integration(platform: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    row = db.query(PlatformIntegration).filter(PlatformIntegration.platform == platform.lower()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Platform integration not found")
    row.is_enabled = not bool(row.is_enabled)
    db.commit()
    return _platform_dto(row)


@router.post("/admin/integrations/platforms/{platform}/test")
def smm_test_platform_integration(platform: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    row = db.query(PlatformIntegration).filter(PlatformIntegration.platform == platform.lower()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Platform integration not found")
    ok = bool(row.client_id or row.api_key_encrypted)
    row.last_tested_at = datetime.now(timezone.utc)
    row.test_status = "ok" if ok else "incomplete"
    row.test_message = "Credentials configured" if ok else "Missing client_id or API key"
    db.commit()
    return {"ok": ok, "status": row.test_status, "message": row.test_message}


# ---------------- Gemini Image & Video Generation ----------------


@router.post("/generations/gemini/image")
def generate_gemini_image(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    if not settings.GEMINI_API_KEY:
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY is not configured")

    client = get_genai_client()
    model = settings.GEMINI_IMAGE_MODEL or "imagen-3.0-generate-002"
    try:
        from google.genai import types

        resp = client.models.generate_images(
            model=model,
            prompt=prompt,
            config=types.GenerateImagesConfig(number_of_images=1, aspect_ratio=payload.get("aspect_ratio", "1:1")),
        )
        images = getattr(resp, "generated_images", None) or []
        if not images:
            raise ValueError("Gemini image generation returned no images")
        img_bytes = images[0].image.image_bytes
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Image generation failed: {exc}")

    out_dir = Path(__file__).resolve().parents[4] / "uploads" / "generated"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"gen_{uuid.uuid4().hex[:12]}.png"
    (out_dir / fname).write_bytes(img_bytes)
    rel_url = f"/uploads/generated/{fname}"
    asset = MediaAsset(
        organization_id=org_id,
        user_id=user_id,
        file_name=fname,
        file_url=rel_url,
        file_size_bytes=len(img_bytes),
        mime_type="image/png",
        media_type="image",
        title=prompt[:200],
        validation_status="passed",
    )
    db.add(asset)
    db.add(
        GenerationJob(
            organization_id=org_id,
            user_id=user_id,
            job_type="image",
            status="completed",
            prompt=prompt,
            model_name=model,
            result_data={"url": rel_url},
        )
    )
    db.commit()
    db.refresh(asset)
    return {"id": asset.id, "url": rel_url, "model": model}


@router.post("/generations/gemini/video")
def generate_gemini_video(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    if not settings.GEMINI_API_KEY:
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY is not configured")

    client = get_genai_client()
    model = settings.GEMINI_VIDEO_MODEL or "veo-3.1-fast-generate-preview"
    try:
        op = client.models.generate_videos(model=model, prompt=prompt)
        op_name = getattr(op, "name", None) or "submitted"
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Video generation failed: {exc}")

    job = GenerationJob(
        organization_id=org_id,
        user_id=user_id,
        job_type="video",
        status="processing",
        prompt=prompt,
        model_name=model,
        result_data={"operation": op_name},
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return {"id": job.id, "operation": op_name, "status": "processing", "model": model}


# ---------------- Cloudinary Signature & Facebook Page Helpers ----------------


@router.post("/media/signature")
def cloudinary_signature():
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY or not settings.CLOUDINARY_API_SECRET:
        return {"mode": "local", "upload_url": "/api/smm/media/upload"}
    ts = int(time.time())
    to_sign = f"timestamp={ts}{settings.CLOUDINARY_API_SECRET}"
    sig = hashlib.sha1(to_sign.encode("utf-8")).hexdigest()
    return {
        "mode": "cloudinary",
        "cloud_name": settings.CLOUDINARY_CLOUD_NAME,
        "api_key": settings.CLOUDINARY_API_KEY,
        "timestamp": ts,
        "signature": sig,
    }


@router.post("/media/complete-upload")
def complete_media_upload(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    url = (payload.get("file_url") or payload.get("secure_url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="file_url is required")
    asset = MediaAsset(
        organization_id=org_id,
        user_id=user_id,
        file_name=payload.get("file_name") or "uploaded_media",
        file_url=url,
        mime_type=payload.get("mime_type") or "image/jpeg",
        media_type=payload.get("media_type") or "image",
        public_id=payload.get("public_id"),
        validation_status="passed",
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return _d(asset)


@router.post("/social/facebook/test")
def test_facebook_account(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    acc_id = payload.get("accountId") or payload.get("id")
    acc = db.query(SocialAccount).filter(SocialAccount.id == acc_id, SocialAccount.organization_id == org_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Social account not found")
    tok = decrypt_token(acc.access_token)
    ver = (settings.META_GRAPH_VERSION or "v23.0").strip()
    with httpx.Client(timeout=15.0) as client:
        r = client.get(f"https://graph.facebook.com/{ver}/{acc.account_id}", params={"fields": "id,name", "access_token": tok})
        if r.status_code >= 400:
            raise HTTPException(status_code=400, detail=r.json().get("error", {}).get("message", "Facebook test failed"))
        return r.json()


# ---------------- Razorpay Payments ----------------


@router.post("/payments/create-order")
def razorpay_create_order(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context)):
    _, org_id = ctx
    if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay credentials are not configured")
    tier = (payload.get("tier") or "pro").lower()
    tier_prices = {"starter": 900, "pro": 2900, "enterprise": 9900}
    amount = int(float(payload.get("amount") or tier_prices.get(tier, 2900)) * 100)
    auth_b64 = base64.b64encode(f"{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}".encode()).decode()
    with httpx.Client(timeout=20.0) as client:
        r = client.post(
            "https://api.razorpay.com/v1/orders",
            headers={"Authorization": f"Basic {auth_b64}", "Content-Type": "application/json"},
            json={"amount": amount, "currency": "INR", "receipt": f"smm_{org_id}_{int(time.time())}"},
        )
        data = r.json()
        if r.status_code >= 400:
            raise HTTPException(status_code=502, detail=data.get("error", {}).get("description", "Failed to create Razorpay order"))
        data["key_id"] = settings.RAZORPAY_KEY_ID
        return data


@router.post("/payments/verify")
def razorpay_verify_payment(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    if not settings.RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay credentials are not configured")
    order_id = str(payload.get("razorpay_order_id") or "")
    payment_id = str(payload.get("razorpay_payment_id") or "")
    signature = str(payload.get("razorpay_signature") or "")
    if not order_id or not payment_id or not signature:
        raise HTTPException(status_code=400, detail="razorpay_order_id, razorpay_payment_id, and razorpay_signature are required")

    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode("utf-8"),
        f"{order_id}|{payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    # Prevent duplicate verification for the same payment_id
    from app.models.smm import SmmAuditLog

    dup = (
        db.query(SmmAuditLog)
        .filter(SmmAuditLog.organization_id == org_id, SmmAuditLog.action == "razorpay_payment_verified")
        .all()
    )
    if any(isinstance(a.details, dict) and a.details.get("payment_id") == payment_id for a in dup):
        raise HTTPException(status_code=409, detail="Payment already verified")

    tier = (payload.get("tier") or "pro").lower()
    sub = db.query(SmmSubscription).filter(SmmSubscription.organization_id == org_id).first()
    if not sub:
        sub = SmmSubscription(organization_id=org_id, tier=tier, status="active")
        db.add(sub)
    else:
        sub.tier = tier
        sub.status = "active"
    db.add(
        SmmAuditLog(
            organization_id=org_id,
            user_id=user_id,
            action="razorpay_payment_verified",
            entity_type="subscription",
            details={"order_id": order_id, "payment_id": payment_id, "tier": tier},
        )
    )
    db.commit()
    db.refresh(sub)
    return {"success": True, "subscription": _d(sub)}


@router.post("/payments/webhook")
async def razorpay_webhook(request: Request, x_razorpay_signature: str | None = Header(None)):
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay webhook secret not configured")
    body = await request.body()
    expected = hmac.new(settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not x_razorpay_signature or not hmac.compare_digest(expected, x_razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid Razorpay webhook signature")
    return {"success": True}
