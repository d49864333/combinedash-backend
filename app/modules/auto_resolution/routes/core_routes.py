import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, or_
from sqlalchemy.orm import Session

from app.core.deps import AuthContext, get_current_auth
from app.core.security import hash_password
from app.database.session import get_db
from app.models.core_ar import (
    AiResponseLog,
    ApiKey,
    Appointment,
    AuditLog,
    BusinessBot,
    Campaign,
    CampaignRecipient,
    Company,
    Contact,
    Conversation,
    Customer,
    Department,
    Invoice,
    KnowledgeBaseDoc,
    Lead,
    Notification,
    Opportunity,
    Organization,
    Plan,
    Role,
    Setting,
    Subscription,
    Team,
    Ticket,
    User,
)
from app.models.smm import (
    Analytics as SmmAnalytics,
    GenerationJob,
    MediaAsset,
    ScheduledPost,
    SocialAccount,
    SmmUser,
)
from app.modules.social_media.services.smm_auth import SUPPORTED_SMM_PLATFORMS, resolve_smm_org_id

router = APIRouter(tags=["Core & CRM"])


def _row_dict(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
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


# ---------------- Dashboard Summary ----------------


def _growth_pct(curr: int, prev: int) -> float | None:
    if prev <= 0:
        return None if curr == 0 else 100.0
    return round(((curr - prev) / prev) * 100.0, 1)


def _resolve_window(range_key: str, start_date: Optional[str], end_date: Optional[str]) -> tuple[datetime, datetime, datetime, datetime]:
    now = datetime.now(timezone.utc)
    rk = (range_key or "14d").lower()
    if rk == "custom" and start_date and end_date:
        try:
            s_dt = datetime.fromisoformat(start_date[:10]).replace(tzinfo=timezone.utc)
            e_dt = datetime.fromisoformat(end_date[:10]).replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
            span = max(timedelta(days=1), e_dt - s_dt)
            return s_dt, e_dt, s_dt - span, s_dt
        except ValueError:
            pass
    if rk == "today":
        s_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return s_dt, now, s_dt - timedelta(days=1), s_dt
    if rk == "this_month":
        s_dt = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        span = max(timedelta(days=1), now - s_dt)
        return s_dt, now, s_dt - span, s_dt
    days = 7 if rk == "7d" else (30 if rk == "30d" else 14)
    s_dt = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return s_dt, now, s_dt - timedelta(days=days), s_dt


@router.get("/core/dashboard/summary")
def core_dashboard_summary(
    range: str = Query("14d"),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    org_id = auth.organization_id
    s_dt, e_dt, prev_s, prev_e = _resolve_window(range, start_date, end_date)

    # AR metrics
    total_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.created_at >= s_dt, Conversation.created_at <= e_dt).scalar() or 0
    prev_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.created_at >= prev_s, Conversation.created_at < prev_e).scalar() or 0
    open_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["open", "in_progress", "pending"])).scalar() or 0
    resolved_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["resolved", "closed"]), Ticket.updated_at >= s_dt, Ticket.updated_at <= e_dt).scalar() or 0
    prev_resolved = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["resolved", "closed"]), Ticket.updated_at >= prev_s, Ticket.updated_at < prev_e).scalar() or 0
    ar_ai_actions = db.query(func.count(AiResponseLog.id)).filter(AiResponseLog.organization_id == org_id, AiResponseLog.created_at >= s_dt, AiResponseLog.created_at <= e_dt).scalar() or 0
    prev_ar_ai = db.query(func.count(AiResponseLog.id)).filter(AiResponseLog.organization_id == org_id, AiResponseLog.created_at >= prev_s, AiResponseLog.created_at < prev_e).scalar() or 0

    all_tickets = db.query(Ticket).filter(Ticket.organization_id == org_id).all()
    ticket_priority = {
        "high": sum(1 for t in all_tickets if t.status in ("open", "in_progress") and t.priority in ("high", "urgent")),
        "medium": sum(1 for t in all_tickets if t.status in ("open", "in_progress") and t.priority == "medium"),
        "low": sum(1 for t in all_tickets if t.status in ("open", "in_progress") and t.priority == "low"),
        "resolved": sum(1 for t in all_tickets if t.status in ("resolved", "closed")),
    }

    # AR Campaign counts
    org_campaigns = db.query(Campaign).filter(Campaign.organization_id == org_id).all()
    camp_ids = [c.id for c in org_campaigns]
    emails_accepted = emails_failed = wa_sent = tg_sent = 0
    if camp_ids:
        camp_chan = {c.id: (c.channel or "").lower() for c in org_campaigns}
        recips = db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id.in_(camp_ids)).all()
        for r in recips:
            ch = camp_chan.get(r.campaign_id, "")
            st = (r.status or "").lower()
            if ch == "email":
                if st in ("sent", "delivered", "read", "replied"):
                    emails_accepted += 1
                elif st == "failed":
                    emails_failed += 1
            elif ch == "whatsapp" and st in ("sent", "delivered", "read", "replied"):
                wa_sent += 1
            elif ch == "telegram" and st in ("sent", "delivered", "read", "replied"):
                tg_sent += 1

    # SMM linkage (strictly tenant-isolated; never falls back to another org)
    smm_user = db.query(SmmUser).filter(SmmUser.email == auth.email).first()
    smm_org_id = resolve_smm_org_id(db, auth, create_if_missing=False)

    smm_available = smm_org_id is not None
    posts_generated = posts_scheduled = posts_published = posts_draft = posts_failed = smm_ai_actions = 0
    prev_posts_gen = prev_posts_sched = prev_posts_pub = prev_smm_ai = 0
    upcoming_posts: list[dict[str, Any]] = []
    smm_posts_all: list[ScheduledPost] = []
    smm_analytics_rows: list[SmmAnalytics] = []

    if smm_org_id is not None:
        smm_posts_all = (
            db.query(ScheduledPost)
            .filter(
                ScheduledPost.organization_id == smm_org_id,
                func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS),
            )
            .all()
        )
        win_posts = [p for p in smm_posts_all if p.created_at and s_dt <= p.created_at.replace(tzinfo=timezone.utc) <= e_dt]
        prev_win_posts = [p for p in smm_posts_all if p.created_at and prev_s <= p.created_at.replace(tzinfo=timezone.utc) < prev_e]

        posts_scheduled = sum(1 for p in smm_posts_all if (p.status or "").lower() == "scheduled")
        posts_published = sum(1 for p in win_posts if (p.status or "").lower() == "published")
        posts_draft = sum(1 for p in smm_posts_all if (p.status or "").lower() == "draft")
        posts_failed = sum(1 for p in win_posts if (p.status or "").lower() == "failed")
        prev_posts_pub = sum(1 for p in prev_win_posts if (p.status or "").lower() == "published")
        prev_posts_sched = sum(1 for p in prev_win_posts if (p.status or "").lower() == "scheduled")

        smm_ai_actions = db.query(func.count(GenerationJob.id)).filter(GenerationJob.organization_id == smm_org_id, GenerationJob.created_at >= s_dt, GenerationJob.created_at <= e_dt).scalar() or 0
        prev_smm_ai = db.query(func.count(GenerationJob.id)).filter(GenerationJob.organization_id == smm_org_id, GenerationJob.created_at >= prev_s, GenerationJob.created_at < prev_e).scalar() or 0
        posts_generated = len(win_posts) or smm_ai_actions
        prev_posts_gen = len(prev_win_posts) or prev_smm_ai

        now_utc = datetime.now(timezone.utc)
        up_rows = (
            db.query(ScheduledPost)
            .filter(
                ScheduledPost.organization_id == smm_org_id,
                func.lower(ScheduledPost.platform).in_(SUPPORTED_SMM_PLATFORMS),
                ScheduledPost.status == "scheduled",
                ScheduledPost.scheduled_time >= now_utc - timedelta(hours=1),
            )
            .order_by(ScheduledPost.scheduled_time.asc())
            .limit(5)
            .all()
        )
        media_ids = [p.media_asset_id for p in up_rows if p.media_asset_id]
        media_map = {m.id: m.file_url for m in db.query(MediaAsset).filter(MediaAsset.id.in_(media_ids)).all()} if media_ids else {}
        for p in up_rows:
            upcoming_posts.append({
                "id": p.id,
                "title": p.title,
                "caption": p.caption,
                "platform": p.platform,
                "scheduled_time": p.scheduled_time.replace(tzinfo=timezone.utc).isoformat() if p.scheduled_time else None,
                "status": p.status,
                "media_url": media_map.get(p.media_asset_id) if p.media_asset_id else None,
            })

        supported_acc_ids = [
            a.id
            for a in db.query(SocialAccount)
            .filter(
                SocialAccount.organization_id == smm_org_id,
                func.lower(SocialAccount.platform).in_(SUPPORTED_SMM_PLATFORMS),
            )
            .all()
        ]
        smm_analytics_rows = (
            db.query(SmmAnalytics)
            .filter(
                SmmAnalytics.social_account_id.in_(supported_acc_ids),
                SmmAnalytics.date >= s_dt.date(),
                SmmAnalytics.date <= e_dt.date(),
            )
            .all()
            if supported_acc_ids
            else []
        )

    # Daily trend (zero-filled)
    conv_by_day: dict[str, int] = {}
    for row in (
        db.query(func.date(Conversation.created_at).label("d"), func.count(Conversation.id).label("c"))
        .filter(Conversation.organization_id == org_id, Conversation.created_at >= s_dt, Conversation.created_at <= e_dt)
        .group_by(func.date(Conversation.created_at))
        .all()
    ):
        conv_by_day[str(row.d)] = int(row.c or 0)
    eng_by_day: dict[str, int] = {}
    for a in smm_analytics_rows:
        k = a.date.isoformat()
        eng_by_day[k] = eng_by_day.get(k, 0) + int(a.engagements or 0)

    trend: list[dict[str, Any]] = []
    cur_d = s_dt.date()
    end_d = e_dt.date()
    while cur_d <= end_d:
        ds = cur_d.isoformat()
        trend.append({"date": ds, "smmEngagements": eng_by_day.get(ds, 0), "arConversations": conv_by_day.get(ds, 0)})
        cur_d += timedelta(days=1)

    # Channel distribution (AR conversations + SMM posts)
    chan_counts: dict[str, int] = {}
    for row in (
        db.query(Conversation.channel, func.count(Conversation.id))
        .filter(Conversation.organization_id == org_id)
        .group_by(Conversation.channel)
        .all()
    ):
        ch = (row[0] or "website").lower()
        chan_counts[ch] = chan_counts.get(ch, 0) + int(row[1] or 0)
    for p in smm_posts_all:
        ch = (p.platform or "").lower()
        if ch:
            chan_counts[ch] = chan_counts.get(ch, 0) + 1
    channel_distribution = [{"channel": k, "count": v} for k, v in sorted(chan_counts.items(), key=lambda x: -x[1])]

    # Recent activity feed
    recent_activity: list[dict[str, Any]] = []
    for c in db.query(Conversation).filter(Conversation.organization_id == org_id).order_by(desc(Conversation.last_message_at)).limit(5).all():
        recent_activity.append({
            "id": f"conv:{c.id}",
            "module": "AR",
            "type": "conversation",
            "title": f"{(c.channel or 'chat').title()} conversation",
            "subtitle": c.intent or c.status or "active",
            "timestamp": (c.last_message_at or c.created_at).isoformat() if (c.last_message_at or c.created_at) else "",
            "status": c.status,
            "href": "/app/inbox",
        })
    for p in sorted(smm_posts_all, key=lambda x: x.updated_at or x.created_at or datetime.min, reverse=True)[:5]:
        recent_activity.append({
            "id": f"post:{p.id}",
            "module": "SMM",
            "type": "post",
            "title": p.title or (p.caption[:48] if p.caption else f"{(p.platform or '').title()} post"),
            "subtitle": f"{(p.platform or 'social').title()} • {p.status}",
            "timestamp": (p.updated_at or p.created_at).isoformat() if (p.updated_at or p.created_at) else "",
            "status": p.status,
            "href": "/app/calendar",
        })
    recent_activity.sort(key=lambda x: x["timestamp"], reverse=True)

    insights: list[dict[str, Any]] = []
    if total_convs > 0:
        ai_handled = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.status == "ai_handled").scalar() or 0
        rate = round((ai_handled / total_convs) * 100, 1)
        insights.append({
            "id": "ar-ai-rate",
            "type": "positive" if rate >= 50 else "info",
            "title": f"AI handled {rate}% of conversations",
            "description": f"{ai_handled} of {total_convs} conversations in this window were resolved automatically.",
        })
    if posts_published > 0 or posts_scheduled > 0:
        insights.append({
            "id": "smm-pipeline",
            "type": "positive",
            "title": f"{posts_published} published, {posts_scheduled} scheduled",
            "description": "Social publishing pipeline is active across your connected channels.",
        })

    return {
        "success": True,
        "data": {
            "window": {"range": range, "startDate": s_dt.date().isoformat(), "endDate": e_dt.date().isoformat()},
            "smmAvailable": smm_available,
            "identityLinked": smm_user is not None,
            "kpis": {
                "postsGenerated": {"value": posts_generated, "growthPct": _growth_pct(posts_generated, prev_posts_gen)},
                "postsScheduled": {"value": posts_scheduled, "growthPct": _growth_pct(posts_scheduled, prev_posts_sched)},
                "postsPublished": {"value": posts_published, "growthPct": _growth_pct(posts_published, prev_posts_pub)},
                "postsDraft": {"value": posts_draft, "growthPct": None},
                "postsFailed": {"value": posts_failed, "growthPct": None},
                "emailsAccepted": {"value": emails_accepted, "growthPct": None},
                "emailsFailed": {"value": emails_failed, "growthPct": None},
                "whatsappSent": {"value": wa_sent, "growthPct": None},
                "telegramSent": {"value": tg_sent, "growthPct": None},
                "totalCampaigns": {
                    "value": len(org_campaigns),
                    "active": sum(1 for c in org_campaigns if c.status in ("sending", "scheduled")),
                    "completed": sum(1 for c in org_campaigns if c.status == "completed"),
                },
                "totalConversations": {"value": total_convs, "growthPct": _growth_pct(total_convs, prev_convs)},
                "openTickets": {"value": open_tickets, "growthPct": None},
                "resolvedTickets": {"value": resolved_tickets, "growthPct": _growth_pct(resolved_tickets, prev_resolved)},
                "aiActions": {
                    "value": ar_ai_actions + smm_ai_actions,
                    "growthPct": _growth_pct(ar_ai_actions + smm_ai_actions, prev_ar_ai + prev_smm_ai),
                    "breakdown": {"ar": ar_ai_actions, "smm": smm_ai_actions},
                },
            },
            "trend": trend,
            "channelDistribution": channel_distribution,
            "ticketPriority": ticket_priority,
            "upcomingPosts": upcoming_posts,
            "recentActivity": recent_activity[:10],
            "insights": insights,
        },
    }


# ---------------- Organization & Users ----------------


@router.get("/organization")
def get_organization(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == auth.organization_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {"success": True, "data": _row_dict(org)}


@router.put("/organization")
@router.patch("/organization")
def update_organization(
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    org = db.query(Organization).filter(Organization.id == auth.organization_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    for field in ["name", "timezone", "owner_email", "plan"]:
        if field in payload:
            setattr(org, field, payload[field])
    db.commit()
    db.refresh(org)
    return {"success": True, "data": _row_dict(org)}


@router.get("/users")
@router.get("/users/manage")
def list_users(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(User).filter(User.organization_id == auth.organization_id).order_by(desc(User.created_at)).all()
    return {"success": True, "data": [_row_dict(r, exclude={"password", "password_hash"}) for r in rows]}


class UserCreate(BaseModel):
    email: str
    full_name: Optional[str] = None
    name: Optional[str] = None
    password: str
    role: str = "support_agent"
    department_id: Optional[str] = None
    team_id: Optional[str] = None


@router.post("/users")
def create_user(
    payload: UserCreate,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    existing = db.query(User).filter(User.email == payload.email.strip().lower()).first()
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")
    user = User(
        organization_id=auth.organization_id,
        email=payload.email.strip().lower(),
        name=(payload.name or payload.full_name or payload.email.split("@")[0]).strip(),
        password=hash_password(payload.password),
        role=payload.role,
        department_id=payload.department_id,
        team_id=payload.team_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"success": True, "data": _row_dict(user, exclude={"password", "password_hash"})}


@router.put("/users/{user_id}")
@router.patch("/users/{user_id}")
def update_user(
    user_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id, User.organization_id == auth.organization_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    for field in ["name", "role", "is_active", "department_id", "team_id"]:
        if field in payload:
            setattr(user, field, payload[field])
    if "full_name" in payload and "name" not in payload:
        user.name = payload["full_name"]
    if payload.get("password"):
        user.password = hash_password(payload["password"])
    db.commit()
    db.refresh(user)
    return {"success": True, "data": _row_dict(user, exclude={"password", "password_hash"})}


@router.delete("/users/{user_id}")
def delete_user(user_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id, User.organization_id == auth.organization_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    db.delete(user)
    db.commit()
    return {"success": True}


# ---------------- Departments, Teams, Roles ----------------


@router.get("/departments")
def list_departments(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Department).filter(Department.organization_id == auth.organization_id).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/departments")
def create_department(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    dept = Department(
        organization_id=auth.organization_id,
        name=payload.get("name", "General"),
        description=payload.get("description"),
    )
    db.add(dept)
    db.commit()
    db.refresh(dept)
    return {"success": True, "data": _row_dict(dept)}


@router.delete("/departments/{dept_id}")
def delete_department(dept_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    dept = db.query(Department).filter(Department.id == dept_id, Department.organization_id == auth.organization_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    db.delete(dept)
    db.commit()
    return {"success": True}


@router.get("/teams")
def list_teams(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Team).filter(Team.organization_id == auth.organization_id).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/teams")
def create_team(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    team = Team(
        organization_id=auth.organization_id,
        department_id=payload.get("department_id"),
        name=payload.get("name", "Support Team"),
        leader_id=payload.get("leader_id"),
    )
    db.add(team)
    db.commit()
    db.refresh(team)
    return {"success": True, "data": _row_dict(team)}


@router.delete("/teams/{team_id}")
def delete_team(team_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    team = db.query(Team).filter(Team.id == team_id, Team.organization_id == auth.organization_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    db.delete(team)
    db.commit()
    return {"success": True}


@router.get("/roles")
def list_roles(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Role).filter(Role.organization_id == auth.organization_id).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/roles")
def create_role(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    role = Role(
        organization_id=auth.organization_id,
        name=payload.get("name", "custom"),
        description=payload.get("description"),
        permissions=payload.get("permissions", []),
    )
    db.add(role)
    db.commit()
    db.refresh(role)
    return {"success": True, "data": _row_dict(role)}


# ---------------- Settings, API Keys, Audit Logs, Notifications, Billing ----------------


@router.get("/settings")
def list_settings(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Setting).filter(Setting.organization_id == auth.organization_id).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.put("/settings")
@router.post("/settings")
def upsert_setting(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    key = payload.get("key")
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    row = db.query(Setting).filter(Setting.organization_id == auth.organization_id, Setting.key == key).first()
    if row:
        row.value = payload.get("value")
    else:
        row = Setting(organization_id=auth.organization_id, key=key, value=payload.get("value"))
        db.add(row)
    db.commit()
    db.refresh(row)
    return {"success": True, "data": _row_dict(row)}


@router.get("/api-keys")
def list_api_keys(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(ApiKey).filter(ApiKey.organization_id == auth.organization_id).all()
    return {"success": True, "data": [_row_dict(r, exclude={"key_hash"}) for r in rows]}


@router.post("/api-keys")
def create_api_key(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    raw_key = f"am_{secrets.token_urlsafe(24)}"
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    item = ApiKey(
        organization_id=auth.organization_id,
        name=payload.get("name", "API Key"),
        key_prefix=raw_key[:12],
        key_hash=key_hash,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    data = _row_dict(item, exclude={"key_hash"})
    data["raw_key"] = raw_key
    return {"success": True, "data": data}


@router.delete("/api-keys/{key_id}")
def delete_api_key(key_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    item = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.organization_id == auth.organization_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="API key not found")
    db.delete(item)
    db.commit()
    return {"success": True}


@router.get("/audit-logs")
def list_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.organization_id == auth.organization_id)
        .order_by(desc(AuditLog.created_at))
        .limit(limit)
        .all()
    )
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.get("/notifications")
def list_notifications(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = (
        db.query(Notification)
        .filter(Notification.organization_id == auth.organization_id, Notification.user_id == auth.user_id)
        .order_by(desc(Notification.created_at))
        .limit(50)
        .all()
    )
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/notifications/{notif_id}/read")
def mark_notification_read(notif_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    row = (
        db.query(Notification)
        .filter(Notification.id == notif_id, Notification.organization_id == auth.organization_id)
        .first()
    )
    if row:
        row.is_read = True
        db.commit()
    return {"success": True}


@router.get("/billing/plans")
def list_billing_plans(db: Session = Depends(get_db)):
    rows = db.query(Plan).filter(Plan.is_active == True).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.get("/billing/subscription")
def get_billing_subscription(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    sub = db.query(Subscription).filter(Subscription.organization_id == auth.organization_id).first()
    return {"success": True, "data": _row_dict(sub) if sub else None}


@router.get("/billing/invoices")
def list_billing_invoices(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = (
        db.query(Invoice)
        .filter(Invoice.organization_id == auth.organization_id)
        .order_by(desc(Invoice.created_at))
        .all()
    )
    return {"success": True, "data": [_row_dict(r) for r in rows]}


# ---------------- CRM: Customers, Companies, Leads, Opportunities, Appointments ----------------


@router.get("/customers")
def list_customers(
    search: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    q = db.query(Customer).filter(Customer.organization_id == auth.organization_id)
    if search and search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(or_(Customer.name.ilike(like), Customer.email.ilike(like), Customer.phone.ilike(like)))
    rows = q.order_by(desc(Customer.created_at)).limit(200).all()
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.get("/companies")
def list_companies(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = (
        db.query(Company)
        .filter(Company.organization_id == auth.organization_id)
        .order_by(desc(Company.created_at))
        .all()
    )
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/companies")
def create_company(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    comp = Company(
        organization_id=auth.organization_id,
        name=payload.get("name", "Company"),
        website=payload.get("website"),
        industry=payload.get("industry"),
        phone=payload.get("phone"),
        email=payload.get("email"),
        address=payload.get("address"),
        city=payload.get("city"),
        country=payload.get("country"),
        size=payload.get("size"),
        description=payload.get("description"),
        owner_id=auth.user_id,
        created_by=auth.user_id,
    )
    db.add(comp)
    db.commit()
    db.refresh(comp)
    return {"success": True, "data": _row_dict(comp)}


@router.delete("/companies/{company_id}")
def delete_company(company_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    comp = db.query(Company).filter(Company.id == company_id, Company.organization_id == auth.organization_id).first()
    if not comp:
        raise HTTPException(status_code=404, detail="Company not found")
    db.delete(comp)
    db.commit()
    return {"success": True}


def _lead_dto(r: Lead) -> dict[str, Any]:
    return {
        "id": r.id,
        "organizationId": r.organization_id,
        "firstName": r.first_name,
        "lastName": r.last_name,
        "email": r.email,
        "phone": r.phone,
        "companyId": r.company_id,
        "companyName": r.company_name,
        "designation": r.designation,
        "website": r.website,
        "status": r.status,
        "source": r.source,
        "score": r.score,
        "priority": r.priority,
        "ownerId": r.owner_id,
        "departmentId": r.department_id,
        "teamId": r.team_id,
        "budget": float(r.budget) if r.budget is not None else None,
        "productInterest": r.product_interest,
        "country": r.country,
        "city": r.city,
        "industry": r.industry,
        "customFields": r.custom_fields or {},
        "convertedToOpportunityId": r.converted_to_opportunity_id,
        "convertedAt": r.converted_at.isoformat() if r.converted_at else None,
        "createdAt": r.created_at.isoformat() if r.created_at else None,
        "updatedAt": r.updated_at.isoformat() if r.updated_at else None,
    }


@router.get("/leads")
def list_leads(
    status: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    ownerId: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    from sqlalchemy import or_

    q = db.query(Lead).filter(Lead.organization_id == auth.organization_id)
    if status:
        q = q.filter(Lead.status == status)
    if source:
        q = q.filter(Lead.source == source)
    if priority:
        q = q.filter(Lead.priority == priority)
    if ownerId:
        q = q.filter(Lead.owner_id == ownerId)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(or_(Lead.first_name.ilike(like), Lead.last_name.ilike(like), Lead.email.ilike(like), Lead.company_name.ilike(like)))
    total = q.count()
    rows = q.order_by(desc(Lead.created_at)).offset((page - 1) * pageSize).limit(pageSize).all()
    sc_rows = (
        db.query(Lead.status, func.count(Lead.id))
        .filter(Lead.organization_id == auth.organization_id)
        .group_by(Lead.status)
        .all()
    )
    return {
        "success": True,
        "data": {
            "leads": [_lead_dto(r) for r in rows],
            "total": total,
            "page": page,
            "pageSize": pageSize,
            "statusCounts": [{"status": st, "count": str(cnt)} for st, cnt in sc_rows],
        },
    }


@router.post("/leads")
def create_lead(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    first_name = (payload.get("firstName") or payload.get("first_name") or "").strip()
    if not first_name:
        email_val = (payload.get("email") or "").strip()
        if email_val and "@" in email_val:
            first_name = email_val.split("@")[0]
        else:
            raise HTTPException(status_code=400, detail="firstName is required")
    valid_statuses = {"new", "contacted", "qualified", "proposal_sent", "negotiation", "won", "lost"}
    valid_sources = {"email", "email_campaign", "website_chat", "whatsapp", "api", "referral", "manual", "import", "other"}
    valid_priorities = {"low", "medium", "high", "urgent"}
    raw_status = (payload.get("status") or "new").lower()
    raw_source = (payload.get("source") or "manual").lower()
    if raw_source == "website":
        raw_source = "website_chat"
    raw_priority = (payload.get("priority") or "medium").lower()
    lead = Lead(
        organization_id=auth.organization_id,
        first_name=first_name,
        last_name=(payload.get("lastName") or payload.get("last_name") or "").strip() or None,
        email=(payload.get("email") or "").strip().lower() or None,
        phone=(payload.get("phone") or "").strip() or None,
        company_id=payload.get("companyId") or payload.get("company_id"),
        company_name=payload.get("companyName") or payload.get("company_name"),
        designation=payload.get("designation"),
        website=payload.get("website"),
        status=raw_status if raw_status in valid_statuses else "new",
        source=raw_source if raw_source in valid_sources else "other",
        priority=raw_priority if raw_priority in valid_priorities else "medium",
        owner_id=payload.get("ownerId") or payload.get("owner_id") or auth.user_id,
        department_id=payload.get("departmentId") or payload.get("department_id"),
        team_id=payload.get("teamId") or payload.get("team_id"),
        product_interest=payload.get("productInterest") or payload.get("product_interest"),
        country=payload.get("country"),
        city=payload.get("city"),
        industry=payload.get("industry"),
        custom_fields=payload.get("customFields") or payload.get("custom_fields") or {},
        created_by=auth.user_id,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return {"success": True, "data": _lead_dto(lead)}


@router.post("/leads/{lead_id}/convert")
def convert_lead(lead_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    opp = Opportunity(
        organization_id=auth.organization_id,
        name=f"{lead.first_name or ''} {lead.last_name or ''}".strip() or lead.company_name or "Converted Opportunity",
        lead_id=lead.id,
        company_id=lead.company_id,
        stage="qualification",
        salesperson_id=lead.owner_id or auth.user_id,
        created_by=auth.user_id,
    )
    db.add(opp)
    db.flush()
    lead.converted_to_opportunity_id = opp.id
    lead.converted_at = datetime.now(timezone.utc)
    lead.status = "converted"
    db.commit()
    db.refresh(opp)
    return {"success": True, "data": _row_dict(opp)}


@router.get("/opportunities")
def list_opportunities(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = (
        db.query(Opportunity)
        .filter(Opportunity.organization_id == auth.organization_id)
        .order_by(desc(Opportunity.created_at))
        .all()
    )
    return {"success": True, "data": [_row_dict(r) for r in rows]}


@router.post("/opportunities")
def create_opportunity(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    opp = Opportunity(
        organization_id=auth.organization_id,
        name=payload.get("name", "Opportunity"),
        stage=payload.get("stage", "prospecting"),
        expected_revenue=payload.get("expected_revenue"),
        probability=payload.get("probability", 10),
        description=payload.get("description"),
        salesperson_id=auth.user_id,
        created_by=auth.user_id,
    )
    db.add(opp)
    db.commit()
    db.refresh(opp)
    return {"success": True, "data": _row_dict(opp)}


@router.get("/appointments")
def list_appointments(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    q = db.query(Appointment).filter(Appointment.organization_id == auth.organization_id)
    if start:
        try:
            q = q.filter(Appointment.start_time >= datetime.fromisoformat(start.replace("Z", "+00:00")))
        except ValueError:
            pass
    if end:
        try:
            q = q.filter(Appointment.start_time <= datetime.fromisoformat(end.replace("Z", "+00:00")))
        except ValueError:
            pass
    if status and status != "all":
        q = q.filter(Appointment.status == status)
    rows = q.order_by(Appointment.start_time.asc()).limit(200).all()
    cust_ids = [r.customer_id for r in rows if r.customer_id]
    cust_map = {
        c.id: {"id": c.id, "name": c.name, "email": c.email, "phone": c.phone}
        for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()
    } if cust_ids else {}
    return {
        "success": True,
        "data": [
            {
                "id": r.id,
                "organizationId": r.organization_id,
                "customerId": r.customer_id,
                "customer": cust_map.get(r.customer_id) if r.customer_id else None,
                "title": r.title,
                "description": r.description,
                "startTime": r.start_time.replace(tzinfo=timezone.utc).isoformat() if r.start_time else None,
                "endTime": r.end_time.replace(tzinfo=timezone.utc).isoformat() if r.end_time else None,
                "status": r.status,
                "provider": r.provider,
                "createdAt": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }
