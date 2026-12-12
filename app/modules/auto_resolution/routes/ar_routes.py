from typing import Any, Optional
import re
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.deps import AuthContext, get_current_auth, require_roles
from app.core.redis_client import is_redis_ready
from app.database.session import get_db
from app.integrations.gemini_rag import gemini_status, qdrant_status
from app.models.core_ar import (
    BusinessBot,
    Campaign,
    Contact,
    Conversation,
    Customer,
    Invoice,
    KnowledgeBaseDoc,
    Message,
    Organization,
    SmtpAccount,
    Ticket,
    User,
)
from app.modules.auto_resolution.services.conversation_service import dispatch_outbound_message
from app.sockets.sio import emit_realtime

router = APIRouter(tags=["Auto Resolution"])


@router.get("/bots")
def list_bots(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bots = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).all()
    return {
        "success": True,
        "data": [
            {
                "id": b.id,
                "name": b.name,
                "aiModel": b.ai_model,
                "isActive": b.is_active,
                "whatsappEnabled": b.whatsapp_enabled,
                "telegramEnabled": b.telegram_enabled,
                "emailEnabled": b.email_enabled,
                "createdAt": b.created_at,
            }
            for b in bots
        ],
    }


@router.get("/knowledge-base/status")
def kb_status(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    total_docs = db.query(KnowledgeBaseDoc).filter(KnowledgeBaseDoc.organization_id == auth.organization_id).count()
    indexed_docs = (
        db.query(KnowledgeBaseDoc)
        .filter(KnowledgeBaseDoc.organization_id == auth.organization_id, KnowledgeBaseDoc.is_indexed == True)
        .count()
    )
    gem = gemini_status()
    return {
        "success": True,
        "data": {
            "qdrant": qdrant_status(),
            "redis": {"connected": is_redis_ready()},
            "documentsCount": total_docs,
            "totalChunks": total_docs,
            "indexedChunks": indexed_docs,
            "unindexedChunks": max(0, total_docs - indexed_docs),
            "embedding": {
                "provider": "gemini",
                "model": settings.GEMINI_EMBEDDING_MODEL,
                "dimensions": settings.EMBEDDING_DIMENSION,
            },
            "aiProvider": "gemini",
            "chatModel": gem.get("chatModel") or settings.GEMINI_MODEL,
            "aiReady": bool(gem.get("connected")),
            "gemini": gem,
        },
    }


@router.get("/conversations")
def list_conversations(
    status: Optional[str] = Query(None),
    channel: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    assignedAgentId: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    q = db.query(Conversation).filter(Conversation.organization_id == auth.organization_id)
    if status:
        q = q.filter(Conversation.status == status)
    if channel:
        q = q.filter(Conversation.channel == channel)
    if assignedAgentId == "me":
        q = q.filter(Conversation.assigned_agent_id == auth.user_id)
    elif assignedAgentId == "unassigned":
        q = q.filter(Conversation.assigned_agent_id == None)
    elif assignedAgentId:
        q = q.filter(Conversation.assigned_agent_id == assignedAgentId)

    convs = q.order_by(Conversation.last_message_at.desc()).limit(100).all()
    cust_ids = list({c.customer_id for c in convs if c.customer_id})
    agent_ids = list({c.assigned_agent_id for c in convs if c.assigned_agent_id})
    cust_map = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    agent_map = {u.id: u for u in db.query(User).filter(User.id.in_(agent_ids)).all()} if agent_ids else {}

    out = []
    search_l = (search or "").strip().lower()
    tag_l = (tag or "").strip().lower()
    for c in convs:
        cust = cust_map.get(c.customer_id)
        ag = agent_map.get(c.assigned_agent_id) if c.assigned_agent_id else None
        display_name = (
            (cust.name or cust.email or cust.phone or cust.channel_user_id) if cust else None
        ) or "Unknown customer"
        conv_tags = c.tags if isinstance(c.tags, list) else []
        if tag_l and not any(tag_l in str(t).lower() for t in conv_tags):
            continue
        if search_l:
            hay = f"{display_name} {cust.email if cust else ''} {cust.phone if cust else ''} {c.subject or ''}".lower()
            if search_l not in hay:
                continue
        out.append(
            {
                "id": c.id,
                "botId": c.bot_id,
                "customerId": c.customer_id,
                "customer": {
                    "id": cust.id,
                    "name": display_name,
                    "email": cust.email,
                    "phone": cust.phone,
                    "channel": cust.channel,
                    "channelUserId": cust.channel_user_id,
                } if cust else None,
                "assignedAgentId": c.assigned_agent_id,
                "assignedAgent": {"id": ag.id, "name": ag.name} if ag else None,
                "channel": c.channel,
                "status": c.status,
                "intent": c.intent,
                "tags": conv_tags,
                "subject": c.subject,
                "lastMessageAt": c.last_message_at.isoformat() if c.last_message_at else None,
            }
        )
    return {"success": True, "data": out}


class AgentReplyBody(BaseModel):
    content: str


@router.post("/conversations/{conversation_id}/messages")
def send_agent_reply(
    conversation_id: str,
    body: AgentReplyBody,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.organization_id == auth.organization_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    msg = Message(conversation_id=conv.id, sender="agent", sender_user_id=auth.user_id, content=body.content, status="pending")
    db.add(msg)
    db.commit()
    db.refresh(msg)
    dispatch_outbound_message(db, conv, msg)
    emit_realtime(
        "new_message",
        {"conversationId": conv.id, "message": {"id": msg.id, "sender": msg.sender, "content": msg.content, "status": msg.status}},
        organization_id=auth.organization_id,
        conversation_id=conv.id,
    )
    return {"success": True, "data": {"id": msg.id, "status": msg.status, "externalId": msg.external_id}}


@router.get("/tickets")
def list_tickets(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Ticket).filter(Ticket.organization_id == auth.organization_id).order_by(Ticket.created_at.desc()).limit(50).all()
    return {"success": True, "data": [{"id": t.id, "subject": t.subject, "status": t.status, "priority": t.priority} for t in rows]}


def _contact_dto(c: Contact) -> dict[str, Any]:
    cf = c.custom_fields if isinstance(c.custom_fields, dict) else {}
    tg_chat_id = cf.get("telegramChatId")
    tg_consent = bool(cf.get("telegramConsent"))
    tg_blocked = bool(cf.get("telegramBlocked"))
    if tg_blocked:
        tg_status = "Bot Blocked"
    elif tg_chat_id:
        tg_status = "Connected"
    else:
        tg_status = "Telegram Chat ID unavailable"

    return {
        "id": c.id,
        "organizationId": c.organization_id,
        "firstName": c.first_name or "",
        "lastName": c.last_name or "",
        "email": c.email,
        "phone": c.phone,
        "emailValid": bool(c.email_valid),
        "phoneValid": bool(c.phone_valid),
        "customFields": cf,
        "telegramChatId": tg_chat_id,
        "telegramUsername": cf.get("telegramUsername"),
        "telegramBotId": cf.get("telegramBotId"),
        "telegramBotName": cf.get("telegramBotName"),
        "telegramLastInteractionAt": cf.get("telegramLastInteractionAt"),
        "telegramBlocked": tg_blocked,
        "telegramStatus": tg_status,
        "telegramEligible": bool(tg_chat_id and not tg_blocked),
        "emailEligible": bool(c.email),
        "whatsappEligible": bool(c.phone),
        "source": c.source or "manual",
        "createdAt": c.created_at.isoformat() if c.created_at else None,
        "updatedAt": c.updated_at.isoformat() if c.updated_at else None,
    }


@router.get("/contacts")
def list_contacts(
    groupId: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    from sqlalchemy import or_
    from app.models.core_ar import ContactGroupMember

    q = db.query(Contact).filter(Contact.organization_id == auth.organization_id)
    if groupId:
        member_ids = [m.contact_id for m in db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == groupId).all()]
        if not member_ids:
            return {"success": True, "data": {"contacts": [], "total": 0, "page": page, "pageSize": pageSize}}
        q = q.filter(Contact.id.in_(member_ids))
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(or_(Contact.first_name.ilike(like), Contact.last_name.ilike(like), Contact.email.ilike(like), Contact.phone.ilike(like)))
    total = q.count()
    rows = q.order_by(Contact.created_at.desc()).offset((page - 1) * pageSize).limit(pageSize).all()
    return {"success": True, "data": {"contacts": [_contact_dto(c) for c in rows], "total": total, "page": page, "pageSize": pageSize}}


@router.post("/contacts")
def create_contact(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.models.core_ar import ContactGroupMember

    first_name = (payload.get("firstName") or payload.get("first_name") or "").strip() or None
    last_name = (payload.get("lastName") or payload.get("last_name") or "").strip() or None
    email = (payload.get("email") or "").strip().lower() or None
    phone = (payload.get("phone") or "").strip() or None
    if not email and not phone and not first_name:
        raise HTTPException(status_code=400, detail="At least firstName, email, or phone is required")
    group_id = payload.get("groupId") or payload.get("group_id")
    existing_by_email = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.email == email).first() if email else None
    existing_by_phone = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.phone == phone).first() if phone else None
    existing = existing_by_email or existing_by_phone
    if existing:
        if group_id:
            already_member = (
                db.query(ContactGroupMember)
                .filter(ContactGroupMember.contact_id == existing.id, ContactGroupMember.contact_group_id == group_id)
                .first()
            )
            if not already_member:
                db.add(ContactGroupMember(contact_id=existing.id, contact_group_id=group_id))
                db.commit()
                db.refresh(existing)
                return {"success": True, "data": _contact_dto(existing)}
            raise HTTPException(status_code=409, detail="This contact is already in the selected group")
        if existing_by_email:
            raise HTTPException(status_code=409, detail="A contact with this email already exists")
        raise HTTPException(status_code=409, detail="A contact with this phone already exists")

    c = Contact(
        organization_id=auth.organization_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone=phone,
        email_valid=bool(email and "@" in email),
        phone_valid=bool(phone and len(re.sub(r"\D", "", phone)) >= 7),
        custom_fields=payload.get("customFields") or payload.get("custom_fields") or {},
        source=payload.get("source") or "manual",
    )
    db.add(c)
    db.flush()
    if group_id:
        db.add(ContactGroupMember(contact_id=c.id, contact_group_id=group_id))
    db.commit()
    db.refresh(c)
    return {"success": True, "data": _contact_dto(c)}


@router.get("/contacts/groups")
def list_contact_groups(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from sqlalchemy import func
    from app.models.core_ar import ContactGroup, ContactGroupMember

    rows = db.query(ContactGroup).filter(ContactGroup.organization_id == auth.organization_id).order_by(ContactGroup.created_at.desc()).all()
    out = []
    for g in rows:
        cnt = db.query(func.count(ContactGroupMember.id)).filter(ContactGroupMember.contact_group_id == g.id).scalar() or 0
        out.append(
            {
                "id": g.id,
                "name": g.name,
                "description": g.description,
                "contactCount": cnt,
                "createdAt": g.created_at.isoformat() if g.created_at else None,
            }
        )
    return {"success": True, "data": out}


@router.post("/contacts/groups")
def create_contact_group(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.models.core_ar import ContactGroup

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Group name is required")
    g = ContactGroup(organization_id=auth.organization_id, name=name, description=payload.get("description"))
    db.add(g)
    db.commit()
    db.refresh(g)
    return {"success": True, "data": {"id": g.id, "name": g.name, "description": g.description, "contactCount": 0, "createdAt": g.created_at.isoformat() if g.created_at else None}}


@router.delete("/contacts/groups/{group_id}")
def delete_contact_group(group_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.models.core_ar import ContactGroup, ContactGroupMember

    g = db.query(ContactGroup).filter(ContactGroup.id == group_id, ContactGroup.organization_id == auth.organization_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Contact group not found")
    db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == group_id).delete()
    db.delete(g)
    db.commit()
    return {"success": True}


@router.post("/contacts/groups/{group_id}/members")
def add_contact_group_members(group_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.models.core_ar import ContactGroup, ContactGroupMember

    g = db.query(ContactGroup).filter(ContactGroup.id == group_id, ContactGroup.organization_id == auth.organization_id).first()
    if not g:
        raise HTTPException(status_code=404, detail="Contact group not found")
    contact_ids = payload.get("contactIds") or payload.get("contact_ids") or ([payload["contactId"]] if payload.get("contactId") else [])
    added = 0
    for cid in contact_ids:
        exists = db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == group_id, ContactGroupMember.contact_id == cid).first()
        if not exists:
            db.add(ContactGroupMember(contact_group_id=group_id, contact_id=cid))
            added += 1
    db.commit()
    return {"success": True, "data": {"added": added}}


@router.get("/contacts/{contact_id}")
def get_contact(contact_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Contact).filter(Contact.id == contact_id, Contact.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    return {"success": True, "data": _contact_dto(c)}


@router.patch("/contacts/{contact_id}")
@router.put("/contacts/{contact_id}")
def update_contact(contact_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Contact).filter(Contact.id == contact_id, Contact.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    if "firstName" in payload or "first_name" in payload:
        c.first_name = (payload.get("firstName") or payload.get("first_name") or "").strip() or None
    if "lastName" in payload or "last_name" in payload:
        c.last_name = (payload.get("lastName") or payload.get("last_name") or "").strip() or None
    if "email" in payload:
        c.email = (payload.get("email") or "").strip().lower() or None
        c.email_valid = bool(c.email and "@" in c.email)
    if "phone" in payload:
        c.phone = (payload.get("phone") or "").strip() or None
        c.phone_valid = bool(c.phone and len(re.sub(r"\D", "", c.phone)) >= 7)
    if "customFields" in payload or "custom_fields" in payload:
        c.custom_fields = payload.get("customFields") or payload.get("custom_fields") or {}
    db.commit()
    db.refresh(c)
    return {"success": True, "data": _contact_dto(c)}


@router.get("/contacts/{contact_id}/history")
def contact_history(contact_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Contact).filter(Contact.id == contact_id, Contact.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    return {"success": True, "data": {"contact": _contact_dto(c), "campaignSends": [], "conversations": []}}


@router.get("/campaigns")
def list_campaigns(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.models.core_ar import ContactGroup

    rows = db.query(Campaign).filter(Campaign.organization_id == auth.organization_id).order_by(Campaign.created_at.desc()).limit(50).all()
    out = []
    for c in rows:
        bot = db.query(BusinessBot).filter(BusinessBot.id == c.bot_id).first() if c.bot_id else None
        grp = db.query(ContactGroup).filter(ContactGroup.id == c.contact_group_id).first() if c.contact_group_id else None
        out.append(
            {
                "id": c.id,
                "name": c.name,
                "channel": c.channel,
                "messageTemplate": c.message_template,
                "emailSubject": c.email_subject,
                "status": c.status,
                "scheduledAt": c.scheduled_at.isoformat() if c.scheduled_at else None,
                "startedAt": c.started_at.isoformat() if c.started_at else None,
                "completedAt": c.completed_at.isoformat() if c.completed_at else None,
                "totalRecipients": c.total_recipients,
                "sentCount": c.sent_count,
                "deliveredCount": c.delivered_count,
                "readCount": c.read_count,
                "failedCount": c.failed_count,
                "repliedCount": c.replied_count,
                "createdAt": c.created_at.isoformat() if c.created_at else None,
                "BusinessBot": {"id": bot.id, "name": bot.name} if bot else None,
                "ContactGroup": {"id": grp.id, "name": grp.name} if grp else None,
            }
        )
    return {"success": True, "data": out}


@router.get("/email-settings/smtp")
def list_smtp(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    from app.modules.auto_resolution.services.email_service import derive_imap_host

    rows = db.query(SmtpAccount).filter(SmtpAccount.organization_id == auth.organization_id).all()
    bot = (
        db.query(BusinessBot)
        .filter(BusinessBot.organization_id == auth.organization_id, BusinessBot.email_enabled == True)
        .first()
    )
    items = []
    for a in rows:
        imap_host = derive_imap_host(a.host, a.from_email)
        smtp_ok = bool(a.last_test_succeeded)
        imap_ok = bool(imap_host and smtp_ok)
        items.append(
            {
                "id": a.id,
                "name": a.name,
                "provider": a.provider or "custom",
                "host": a.host,
                "port": a.port,
                "secure": a.secure,
                "username": a.username,
                "fromName": a.from_name,
                "fromEmail": a.from_email,
                "replyToEmail": a.reply_to_email,
                "bounceEmail": a.bounce_email,
                "dkimSelector": a.dkim_selector,
                "isDefault": a.is_default,
                "lastTestedAt": a.last_tested_at.isoformat() if a.last_tested_at else None,
                "lastTestSucceeded": a.last_test_succeeded,
                "domainStatus": {
                    "spf": "configured" if a.from_email else "unconfigured",
                    "dkim": "configured" if a.dkim_selector else "unconfigured",
                },
                "channelStatus": {
                    "smtpStatus": "connected" if smtp_ok else ("failed" if a.last_test_succeeded is False else "disconnected"),
                    "imapStatus": "connected" if imap_ok else "disconnected",
                    "outgoingActive": smtp_ok,
                    "incomingActive": imap_ok and bool(bot),
                    "autoReplyEnabled": bool(bot and bot.email_enabled and bot.is_active),
                    "lastEmailSyncAt": bot.last_email_sync_at.isoformat() if bot and bot.last_email_sync_at else None,
                },
            }
        )
    return {"success": True, "data": items}


@router.get("/admin/stats")
def admin_stats(auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    total_orgs = db.query(Organization).count()
    active_orgs = db.query(Organization).filter(Organization.is_active == True).count()
    suspended_orgs = max(0, total_orgs - active_orgs)
    free_orgs = db.query(Organization).filter(Organization.plan == "free").count()
    enterprise_orgs = db.query(Organization).filter(Organization.plan == "enterprise").count()
    paid_invoices = db.query(Invoice).filter(Invoice.status == "paid").all() if "Invoice" in globals() else []
    total_revenue = sum(float(inv.amount_usd or 0) for inv in paid_invoices)
    return {
        "success": True,
        "data": {
            "totalOrganizations": total_orgs,
            "activeOrganizations": active_orgs,
            "suspendedOrganizations": suspended_orgs,
            "totalUsers": db.query(User).count(),
            "totalConversations": db.query(Conversation).count(),
            "totalTickets": db.query(Ticket).count(),
            "totalBots": db.query(BusinessBot).count(),
            "totalRevenueUsd": round(total_revenue, 2),
            "estimatedMonthlyRevenueUsd": round(total_revenue, 2),
            "freeOrganizations": free_orgs,
            "enterpriseOrganizations": enterprise_orgs,
        },
    }
