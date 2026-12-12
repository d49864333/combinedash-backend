import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.core.deps import AuthContext, get_current_auth
from app.database.session import get_db
from app.models.smm import (
    Approval,
    BrandProfile,
    Collection,
    CollectionMedia,
    Content,
    MediaAsset,
    MediaCategory,
    QualityReport,
    SmmAuditLog,
    SmmCampaign,
    SmmNotification,
    SmmOrganization,
    SmmSubscription,
    SmmUser,
)
from app.modules.social_media.services.smm_auth import get_smm_context

router = APIRouter(tags=["SMM Core"])

UPLOAD_DIR = Path(__file__).resolve().parents[4] / "uploads" / "media"


def _to_dict(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in obj.__table__.columns:
        val = getattr(obj, col.name)
        if hasattr(val, "isoformat"):
            val = val.isoformat()
        elif val is not None and type(val).__name__ == "Decimal":
            val = float(val)
        out[col.name] = val
    return out


@router.get("/auth/me")
def smm_me(
    auth: AuthContext = Depends(get_current_auth),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    smm_user_id, smm_org_id = ctx
    user = db.query(SmmUser).filter(SmmUser.id == smm_user_id).first()
    org = db.query(SmmOrganization).filter(SmmOrganization.id == smm_org_id).first()
    return {
        "id": smm_user_id,
        "email": auth.email,
        "full_name": user.full_name if user else auth.email,
        "role": user.role if user else auth.role,
        "organization_id": smm_org_id,
        "organization": _to_dict(org) if org else None,
    }


@router.get("/organizations")
def list_smm_orgs(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    org = db.query(SmmOrganization).filter(SmmOrganization.id == org_id).first()
    return [_to_dict(org)] if org else []


# ---------------- Brand Profiles ----------------


@router.get("/brand-profiles")
def list_brand_profiles(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(BrandProfile).filter(BrandProfile.organization_id == org_id).order_by(desc(BrandProfile.created_at)).all()
    return [_to_dict(r) for r in rows]


@router.post("/brand-profiles")
def create_brand_profile(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    bp = BrandProfile(
        organization_id=org_id,
        user_id=user_id,
        name=payload.get("name", "Brand Profile"),
        industry=payload.get("industry"),
        tagline=payload.get("tagline"),
        location=payload.get("location"),
        timings=payload.get("timings"),
        logo_url=payload.get("logo_url"),
        tone_of_voice=payload.get("tone_of_voice"),
        target_audience=payload.get("target_audience"),
        brand_guidelines=payload.get("brand_guidelines"),
        cta=payload.get("cta"),
        avoid=payload.get("avoid"),
        key_themes=payload.get("key_themes"),
        hashtags=payload.get("hashtags"),
        color_palette=payload.get("color_palette"),
        meta_info=payload.get("meta_info"),
    )
    db.add(bp)
    db.commit()
    db.refresh(bp)
    return _to_dict(bp)


@router.put("/brand-profiles/{bp_id}")
@router.patch("/brand-profiles/{bp_id}")
def update_brand_profile(
    bp_id: int,
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    bp = db.query(BrandProfile).filter(BrandProfile.id == bp_id, BrandProfile.organization_id == org_id).first()
    if not bp:
        raise HTTPException(status_code=404, detail="Brand profile not found")
    for field in [
        "name",
        "industry",
        "tagline",
        "location",
        "timings",
        "logo_url",
        "tone_of_voice",
        "target_audience",
        "brand_guidelines",
        "cta",
        "avoid",
        "key_themes",
        "hashtags",
        "color_palette",
        "meta_info",
    ]:
        if field in payload:
            setattr(bp, field, payload[field])
    db.commit()
    db.refresh(bp)
    return _to_dict(bp)


@router.delete("/brand-profiles/{bp_id}")
def delete_brand_profile(bp_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    bp = db.query(BrandProfile).filter(BrandProfile.id == bp_id, BrandProfile.organization_id == org_id).first()
    if not bp:
        raise HTTPException(status_code=404, detail="Brand profile not found")
    db.delete(bp)
    db.commit()
    return {"success": True}


# ---------------- Campaigns & Content ----------------


@router.get("/campaigns")
def list_smm_campaigns(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(SmmCampaign).filter(SmmCampaign.organization_id == org_id).order_by(desc(SmmCampaign.created_at)).all()
    return [_to_dict(r) for r in rows]


def _resolve_brand_profile_id(db: Session, org_id: int, raw_id: Any) -> int:
    if raw_id is not None:
        bp = (
            db.query(BrandProfile)
            .filter(BrandProfile.id == int(raw_id), BrandProfile.organization_id == org_id)
            .first()
        )
        if not bp:
            raise HTTPException(status_code=404, detail="Brand profile not found for organization")
        return bp.id
    bp = (
        db.query(BrandProfile)
        .filter(BrandProfile.organization_id == org_id)
        .order_by(BrandProfile.id.asc())
        .first()
    )
    if not bp:
        raise HTTPException(status_code=400, detail="brand_profile_id is required; create a brand profile first")
    return bp.id


@router.post("/campaigns")
def create_smm_campaign(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    brand_profile_id = _resolve_brand_profile_id(db, org_id, payload.get("brand_profile_id"))
    c = SmmCampaign(
        organization_id=org_id,
        title=payload.get("title", "Campaign"),
        objective=payload.get("objective"),
        status=payload.get("status", "draft"),
        brand_profile_id=brand_profile_id,
        tags=payload.get("tags"),
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _to_dict(c)


@router.get("/content")
def list_content(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(Content).filter(Content.organization_id == org_id).order_by(desc(Content.created_at)).all()
    return [_to_dict(r) for r in rows]


@router.post("/content")
def create_content(
    payload: dict[str, Any],
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    brand_profile_id = _resolve_brand_profile_id(db, org_id, payload.get("brand_profile_id"))
    caption = payload.get("caption") or ""
    c = Content(
        organization_id=org_id,
        creator_id=user_id,
        title=payload.get("title", "Post"),
        caption=caption,
        hashtags=payload.get("hashtags", []),
        target_platforms=payload.get("target_platforms", ["instagram"]),
        status=payload.get("status", "draft"),
        meta_info=payload.get("meta_info") or {},
        brand_profile_id=brand_profile_id,
        campaign_id=payload.get("campaign_id"),
        media_asset_id=payload.get("media_asset_id"),
        sha256_hash=hashlib.sha256(caption.encode("utf-8")).hexdigest() if caption else None,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _to_dict(c)


@router.delete("/content/{content_id}")
def delete_content(content_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    c = db.query(Content).filter(Content.id == content_id, Content.organization_id == org_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Content not found")
    db.delete(c)
    db.commit()
    return {"success": True}


# ---------------- Media, Categories, Collections ----------------


def _resolve_media_dict(r: MediaAsset) -> dict[str, Any]:
    d = _to_dict(r)
    url = str(d.get("file_url") or "")
    if "res.cloudinary.com" in url:
        fname = (r.file_name or "").strip()
        base_uploads = Path(__file__).resolve().parents[4] / "uploads" / "smm"
        for sub, prefix in [("", "/uploads/smm"), ("ai_images", "/uploads/smm/ai_images"), ("ai_videos", "/uploads/smm/ai_videos")]:
            cand_dir = base_uploads / sub if sub else base_uploads
            if fname and (cand_dir / fname).exists():
                d["file_url"] = f"{prefix}/{fname}"
                break
    return d


@router.get("/media")
def list_media(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(MediaAsset).filter(MediaAsset.organization_id == org_id).order_by(desc(MediaAsset.created_at)).all()
    return [_resolve_media_dict(r) for r in rows]


@router.post("/media/upload")
async def upload_media(
    file: UploadFile = File(...),
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    user_id, org_id = ctx
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    raw = await file.read()
    digest = hashlib.sha256(raw).hexdigest()
    safe_name = f"{digest[:12]}_{file.filename or 'asset'}"
    dest = UPLOAD_DIR / safe_name
    dest.write_bytes(raw)
    mime = file.content_type or "application/octet-stream"
    mtype = "video" if mime.startswith("video/") else "image"
    asset = MediaAsset(
        organization_id=org_id,
        user_id=user_id,
        file_name=file.filename or safe_name,
        file_url=f"/uploads/media/{safe_name}",
        file_size_bytes=len(raw),
        mime_type=mime,
        media_type=mtype,
        sha256_hash=digest,
        validation_status="passed",
        quality_score=100.0,
        meta_info={},
        tags=[],
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return _to_dict(asset)


@router.delete("/media/{media_id}")
def delete_media(media_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    asset = db.query(MediaAsset).filter(MediaAsset.id == media_id, MediaAsset.organization_id == org_id).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Media asset not found")
    db.delete(asset)
    db.commit()
    return {"success": True}


@router.get("/media-categories")
def list_media_categories(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(MediaCategory).filter(MediaCategory.organization_id == org_id).all()
    return [_to_dict(r) for r in rows]


@router.post("/media-categories")
def create_media_category(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    cat = MediaCategory(organization_id=org_id, name=payload.get("name", "General"), color=payload.get("color", "#6366f1"))
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return _to_dict(cat)


@router.get("/collections")
def list_collections(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(Collection).filter(Collection.organization_id == org_id).order_by(desc(Collection.created_at)).all()
    return [_to_dict(r) for r in rows]


@router.post("/collections")
def create_collection(payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    col = Collection(organization_id=org_id, user_id=user_id, name=payload.get("name", "Collection"), description=payload.get("description"))
    db.add(col)
    db.commit()
    db.refresh(col)
    return _to_dict(col)


@router.post("/collections/{col_id}/media")
def add_media_to_collection(col_id: int, payload: dict[str, Any], ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    col = db.query(Collection).filter(Collection.id == col_id, Collection.organization_id == org_id).first()
    if not col:
        raise HTTPException(status_code=404, detail="Collection not found")
    asset_id = payload.get("media_asset_id")
    if not asset_id:
        raise HTTPException(status_code=400, detail="media_asset_id required")
    asset = db.query(MediaAsset).filter(MediaAsset.id == asset_id, MediaAsset.organization_id == org_id).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Media asset not found")
    existing = db.query(CollectionMedia).filter(CollectionMedia.collection_id == col_id, CollectionMedia.media_asset_id == asset_id).first()
    if not existing:
        db.add(CollectionMedia(collection_id=col_id, media_asset_id=asset_id))
        db.commit()
    return {"success": True}


# ---------------- Approvals, Quality, Notifications, Audit, Subscriptions ----------------


@router.get("/approvals")
def list_approvals(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    org_content_ids = [c.id for c in db.query(Content.id).filter(Content.organization_id == org_id).all()]
    if not org_content_ids:
        return []
    rows = db.query(Approval).filter(Approval.content_id.in_(org_content_ids)).order_by(desc(Approval.created_at)).limit(100).all()
    return [_to_dict(r) for r in rows]


@router.post("/approvals/{approval_id}/approve")
def approve_item(approval_id: int, ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    user_id, org_id = ctx
    ap = (
        db.query(Approval)
        .join(Content, Approval.content_id == Content.id)
        .filter(Approval.id == approval_id, Content.organization_id == org_id)
        .first()
    )
    if not ap:
        raise HTTPException(status_code=404, detail="Approval not found")
    ap.status = "approved"
    ap.reviewer_id = user_id
    ap.reviewed_at = datetime.now(timezone.utc)
    db.commit()
    return _to_dict(ap)


@router.get("/quality-check/reports")
def list_quality_reports(
    limit: int = 50,
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    rows = db.query(QualityReport).filter(QualityReport.organization_id == org_id).order_by(desc(QualityReport.created_at)).limit(limit).all()
    return {"reports": [_to_dict(r) for r in rows], "total": len(rows)}


@router.get("/content/quality-check/all")
def content_quality_check_all(
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    _, org_id = ctx
    contents = db.query(Content).filter(Content.organization_id == org_id).order_by(desc(Content.created_at)).limit(50).all()
    items = []
    for c in contents:
        rep = (
            db.query(QualityReport)
            .filter(QualityReport.organization_id == org_id, QualityReport.content_id == c.id)
            .order_by(desc(QualityReport.created_at))
            .first()
        )
        score = float(rep.quality_score) if rep and rep.quality_score is not None else (float(c.quality_score) if c.quality_score is not None else 0.0)
        decision = rep.decision if rep else ("PASS" if score >= 80 else "PENDING")
        platforms = c.target_platforms if isinstance(c.target_platforms, list) and c.target_platforms else ["instagram"]
        items.append(
            {
                "content_id": c.id,
                "media_asset_id": c.media_asset_id,
                "title": c.title,
                "platform": platforms[0],
                "overall_score": round(score),
                "passed": decision == "PASS" or score >= 80,
                "status": "PASSED" if (decision == "PASS" or score >= 80) else ("PENDING" if not rep else "NEEDS_ATTENTION"),
                "decision": decision,
                "duplicate_status": rep.duplicate_status if rep else ("DUPLICATE" if c.is_duplicate else "UNIQUE"),
                "similarity_score": float(rep.similarity_score or 0.0) if rep else 0.0,
                "issues": rep.issues if rep and isinstance(rep.issues, list) else [],
                "suggestions": rep.suggestions if rep and isinstance(rep.suggestions, list) else [],
                "gates": (rep.metrics or {}).get("gates", {}) if rep and isinstance(rep.metrics, dict) else {},
            }
        )
    return {"items": items, "total": len(items)}


@router.post("/content/{content_id}/quality-check")
def run_content_quality_check(
    content_id: int,
    ctx: tuple[int, int] = Depends(get_smm_context),
    db: Session = Depends(get_db),
):
    import json
    from app.integrations.gemini_rag import generate_gemini_reply

    _, org_id = ctx
    c = db.query(Content).filter(Content.id == content_id, Content.organization_id == org_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Content not found")
    brand = db.query(BrandProfile).filter(BrandProfile.id == c.brand_profile_id).first() if c.brand_profile_id else None
    prompt = (
        f"Evaluate this social media post for grammar, readability, hashtag relevance, and brand alignment.\n"
        f"Brand: {brand.name if brand else 'General'} (Tone: {brand.tone_of_voice if brand else 'Neutral'})\n"
        f"Title: {c.title}\nCaption: {c.caption or ''}\nHashtags: {c.hashtags or []}\n"
        "Return JSON with keys: quality_score (0-100 number), decision ('PASS' or 'NEEDS_ATTENTION'), "
        "issues (array of strings), suggestions (array of strings)."
    )
    res = generate_gemini_reply(
        system_prompt="You are a strict social media quality reviewer. Return valid JSON only.",
        user_message=prompt,
        json_mode=True,
    )
    parsed = json.loads(res.get("text", "{}"))
    score = float(parsed.get("quality_score", 0))
    decision = str(parsed.get("decision") or ("PASS" if score >= 80 else "NEEDS_ATTENTION"))
    rep = QualityReport(
        asset_type="content",
        content_id=c.id,
        organization_id=org_id,
        brand_profile_id=c.brand_profile_id,
        decision=decision,
        quality_score=score,
        duplicate_status="DUPLICATE" if c.is_duplicate else "UNIQUE",
        issues=parsed.get("issues", []),
        suggestions=parsed.get("suggestions", []),
    )
    c.quality_score = score
    c.validation_status = decision.lower()
    db.add(rep)
    db.commit()
    db.refresh(rep)
    return _to_dict(rep)


@router.get("/notifications")
def list_smm_notifications(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(SmmNotification).filter(SmmNotification.organization_id == org_id).order_by(desc(SmmNotification.created_at)).limit(50).all()
    return [_to_dict(r) for r in rows]


@router.get("/audit-logs")
def list_smm_audit_logs(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    rows = db.query(SmmAuditLog).filter(SmmAuditLog.organization_id == org_id).order_by(desc(SmmAuditLog.created_at)).limit(100).all()
    return [_to_dict(r) for r in rows]


@router.get("/subscriptions")
def get_smm_subscription(ctx: tuple[int, int] = Depends(get_smm_context), db: Session = Depends(get_db)):
    _, org_id = ctx
    sub = db.query(SmmSubscription).filter(SmmSubscription.organization_id == org_id).first()
    return _to_dict(sub) if sub else None
