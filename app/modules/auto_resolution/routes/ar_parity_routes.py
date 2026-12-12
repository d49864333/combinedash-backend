import csv
import io
import ipaddress
import re
import secrets
import socket
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
import jwt
import openpyxl
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import desc, func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config.settings import settings
from app.core.deps import AuthContext, get_current_auth, require_roles
from app.core.redis_client import is_redis_ready
from app.core.security import create_access_token, decrypt_token, encrypt_token, hash_password
from app.database.session import check_db_health, get_db
from app.integrations.gemini_rag import embed_text, generate_gemini_reply, get_qdrant_client, index_kb_document, qdrant_status, retrieve_kb_chunks
from app.models.core_ar import (
    AiResponseLog,
    Appointment,
    AuditLog,
    BusinessBot,
    Campaign,
    CampaignRecipient,
    Company,
    Contact,
    ContactGroup,
    ContactGroupMember,
    Conversation,
    Customer,
    Department,
    Invoice,
    KnowledgeBaseDoc,
    Lead,
    Message,
    Notification,
    Opportunity,
    Organization,
    Plan,
    RagFeedback,
    Role,
    SmtpAccount,
    Subscription,
    SystemSetting,
    Team,
    Ticket,
    User,
    Workflow,
)
from app.models.smm import PlatformIntegration
from app.modules.auto_resolution.services.conversation_service import dispatch_outbound_message
from app.modules.auto_resolution.services.email_service import send_with_smtp_account
from app.modules.auto_resolution.services.telegram_service import delete_webhook, get_me, get_webhook_info, send_message_detailed, set_webhook
from app.modules.auto_resolution.services.whatsapp_service import (
    fetch_templates as fetch_wa_templates,
    send_media_message as send_wa_media,
    send_template_message as send_wa_template,
    send_text_message,
    validate_phone_number as validate_wa_phone,
)
from app.sockets.sio import emit_realtime

router = APIRouter(tags=["Auto Resolution & Core Parity"])


def _row(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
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


# ---------------- Auth helpers ----------------


@router.post("/auth/forgot-password")
def forgot_password(payload: dict[str, Any]):
    return {"success": True, "message": "If an account exists for that email, a reset link has been queued."}


@router.post("/auth/reset-password")
def reset_password(payload: dict[str, Any]):
    return {"success": True, "message": "Password reset endpoint ready."}


# ---------------- Conversations extended ----------------


@router.post("/conversations/{conv_id}/reply")
def reply_conversation(
    conv_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    text = (payload.get("content") or payload.get("message") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="content is required")
    msg = Message(
        conversation_id=conv.id,
        sender="agent",
        sender_user_id=auth.user_id,
        content=text,
        status="sent",
    )
    db.add(msg)
    conv.last_message_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(msg)
    dispatch_outbound_message(db, conv, msg)
    return {"success": True, "data": _row(msg)}


@router.post("/conversations/{conv_id}/assign")
@router.patch("/conversations/{conv_id}/assign")
def assign_conversation(
    conv_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.assigned_agent_id = payload.get("agentId") or payload.get("assigned_agent_id") or auth.user_id
    db.commit()
    return {"success": True, "data": _row(conv)}


@router.post("/conversations/{conv_id}/escalate")
def escalate_conversation(conv_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.status = "escalated"
    conv.priority = "urgent"
    db.commit()
    return {"success": True, "data": _row(conv)}


@router.post("/conversations/{conv_id}/transfer")
def transfer_conversation(
    conv_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.assigned_agent_id = payload.get("agentId") or payload.get("assigned_agent_id")
    db.commit()
    return {"success": True, "data": _row(conv)}


@router.patch("/conversations/{conv_id}/tags")
@router.post("/conversations/{conv_id}/tags")
def update_conversation_tags(
    conv_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.tags = payload.get("tags", [])
    db.commit()
    return {"success": True, "data": _row(conv)}


@router.post("/conversations/simulate")
def simulate_conversation(
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    query = (payload.get("message") or payload.get("query") or "").strip()
    bot_id = payload.get("botId") or payload.get("bot_id")
    bot = (
        db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
        if bot_id
        else db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).first()
    )
    chunks = retrieve_kb_chunks(auth.organization_id, query, top_k=4)
    res = generate_gemini_reply(
        system_prompt=(bot.system_prompt if bot and bot.system_prompt else "You are a helpful AI assistant."),
        user_message=query,
        chunks=chunks,
    )
    return {"success": True, "data": {"reply": res.get("text", ""), "model": res.get("model"), "chunks": chunks}}


# ---------------- Knowledge Base extended ----------------


@router.post("/knowledge-base/upload")
async def upload_kb_file(
    file: UploadFile = File(...),
    botId: str | None = Form(None),
    title: str | None = Form(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    text = raw.decode("utf-8", errors="ignore").strip()
    doc_title = title or file.filename or "Uploaded Document"
    target_bot_id = botId
    if not target_bot_id:
        default_bot = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).first()
        if not default_bot:
            raise HTTPException(status_code=400, detail="botId is required")
        target_bot_id = default_bot.id
    kb_type = "pdf" if (file.filename or "").lower().endswith(".pdf") else "document"
    if kb_type == "pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(raw))
            extracted = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
            if extracted:
                text = extracted
        except Exception:
            pass
    doc = KnowledgeBaseDoc(
        organization_id=auth.organization_id,
        bot_id=target_bot_id,
        title=doc_title,
        type=kb_type,
        content=text[:50000] or f"Uploaded file: {doc_title}",
        is_indexed=False,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    try:
        count = index_kb_document(
            doc_id=doc.id,
            organization_id=auth.organization_id,
            bot_id=doc.bot_id,
            title=doc_title,
            content=doc.content,
        )
        if count > 0:
            doc.is_indexed = True
            doc.vector_id = doc.id
            db.commit()
            db.refresh(doc)
    except Exception:
        pass
    return {"success": True, "data": {**_row(doc), "sourceType": doc.type, "status": "indexed" if doc.is_indexed else "pending", "chunkCount": 1}}


@router.post("/knowledge-base/migrate")
def migrate_kb_to_qdrant(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    docs = (
        db.query(KnowledgeBaseDoc)
        .filter(KnowledgeBaseDoc.organization_id == auth.organization_id, KnowledgeBaseDoc.is_indexed == False)
        .all()
    )
    migrated = 0
    for doc in docs:
        try:
            count = index_kb_document(
                doc_id=doc.id,
                organization_id=auth.organization_id,
                bot_id=doc.bot_id,
                title=doc.title,
                content=doc.content or "",
            )
            if count > 0:
                doc.is_indexed = True
                doc.vector_id = doc.id
                migrated += 1
        except Exception:
            continue
    db.commit()
    return {"success": True, "data": {"migrated": migrated, "total": len(docs)}}


@router.post("/knowledge-base/{doc_id}/reindex")
def reindex_kb_doc(doc_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    doc = db.query(KnowledgeBaseDoc).filter(KnowledgeBaseDoc.id == doc_id, KnowledgeBaseDoc.organization_id == auth.organization_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    count = index_kb_document(
        doc_id=doc.id,
        organization_id=auth.organization_id,
        bot_id=doc.bot_id,
        title=doc.title,
        content=doc.content or "",
    )
    if count > 0:
        doc.is_indexed = True
        doc.vector_id = doc.id
    db.commit()
    return {"success": True, "data": {**_row(doc), "sourceType": doc.type, "status": "indexed" if doc.is_indexed else "pending", "chunkCount": count or 1}}


@router.get("/knowledge-base/{doc_id}/status")
def get_kb_doc_status(doc_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    doc = db.query(KnowledgeBaseDoc).filter(KnowledgeBaseDoc.id == doc_id, KnowledgeBaseDoc.organization_id == auth.organization_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"success": True, "data": {"id": doc.id, "status": "indexed" if doc.is_indexed else "pending", "isIndexed": bool(doc.is_indexed), "chunkCount": 1}}


@router.patch("/knowledge-base/{doc_id}/status")
def update_kb_doc_status(doc_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    doc = db.query(KnowledgeBaseDoc).filter(KnowledgeBaseDoc.id == doc_id, KnowledgeBaseDoc.organization_id == auth.organization_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if "isActive" in payload:
        doc.is_indexed = bool(payload["isActive"])
    elif "isIndexed" in payload:
        doc.is_indexed = bool(payload["isIndexed"])
    db.commit()
    return {"success": True, "data": {"id": doc.id, "status": "indexed" if doc.is_indexed else "pending", "isIndexed": bool(doc.is_indexed)}}


# ---------------- Channels & SMTP extended ----------------


@router.get("/channels/telegram/{bot_id}")
def get_telegram_status(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    token = decrypt_token(bot.telegram_bot_token) if bot.telegram_bot_token else ""
    me = get_me(token) if token else None
    wh = get_webhook_info(token) if token else None
    return {"success": True, "data": {"enabled": bot.telegram_enabled, "tokenConfigured": bool(bot.telegram_bot_token), "bot": me, "webhook": wh}}


@router.post("/channels/telegram/{bot_id}/webhook")
def register_telegram_webhook(
    bot_id: str,
    payload: dict[str, Any] | None = None,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot or not bot.telegram_bot_token:
        raise HTTPException(status_code=400, detail="Set and save a Telegram bot token first")
    token = decrypt_token(bot.telegram_bot_token)
    base = ((payload or {}).get("publicBaseUrl") or settings.PUBLIC_BASE_URL or "").rstrip("/")
    if not base.startswith("https://"):
        raise HTTPException(status_code=400, detail=f"Telegram requires an HTTPS webhook URL. Current PUBLIC_BASE_URL is '{settings.PUBLIC_BASE_URL}'.")
    webhook_url = f"{base}/api/v1/webhooks/telegram/{bot.id}"
    res = set_webhook(token, webhook_url, secret_token=settings.TELEGRAM_WEBHOOK_SECRET or None)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=f"Telegram rejected webhook registration: {res.get('error')}")
    bot.telegram_webhook_configured = True
    bot.telegram_enabled = True
    db.commit()
    return {"success": True, "data": {"webhookUrl": webhook_url, "configured": True}}


@router.post("/channels/telegram/{bot_id}/test")
def test_telegram_send(
    bot_id: str,
    payload: dict[str, Any] | None = None,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot or not bot.telegram_bot_token:
        raise HTTPException(status_code=400, detail="Save a Telegram bot token first")
    token = decrypt_token(bot.telegram_bot_token)
    me_res = get_me(token)
    if not me_res.get("ok"):
        raise HTTPException(status_code=400, detail=f"Invalid Telegram bot token: {me_res.get('error') or 'Verification failed'}")

    info_res = get_webhook_info(token)
    info = info_res.get("result") if info_res.get("ok") else {}
    expected_webhook = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/api/v1/webhooks/telegram/{bot.id}"
    webhook_set = bool(info and info.get("url") == expected_webhook)
    if bot.telegram_webhook_configured != webhook_set:
        bot.telegram_webhook_configured = webhook_set
        db.commit()

    chat_id = str((payload or {}).get("chatId") or "").strip()
    test_sent = False
    test_err = None
    if chat_id:
        send_res = send_message_detailed(token, chat_id, (payload or {}).get("text") or f"Test message from {bot.name} (Aminoid AI)")
        test_sent = bool(send_res.get("ok"))
        if not test_sent:
            test_err = send_res.get("error") or "Failed to send test message"

    uname = (me_res.get("result") or {}).get("username")
    return {
        "success": True,
        "data": {
            "tokenValid": True,
            "botUsername": f"@{uname}" if uname else None,
            "botName": (me_res.get("result") or {}).get("first_name"),
            "webhookUrl": (info or {}).get("url") or None,
            "expectedWebhookUrl": expected_webhook,
            "webhookSet": webhook_set,
            "pendingUpdateCount": (info or {}).get("pending_update_count", 0),
            "lastErrorMessage": (info or {}).get("last_error_message"),
            "testMessageSent": test_sent,
            "testMessageError": test_err,
        },
    }


@router.get("/channels/gmail/auth-url")
def gmail_auth_url():
    client_id = settings.GMAIL_CLIENT_ID or settings.GOOGLE_CLIENT_ID
    redirect_uri = settings.GMAIL_REDIRECT_URI or f"{settings.PUBLIC_BASE_URL.rstrip('/')}/api/v1/channels/gmail/callback"
    if not client_id:
        raise HTTPException(status_code=503, detail="Gmail OAuth client credentials are not configured; use SMTP+IMAP or configure GMAIL_CLIENT_ID.")
    params = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "scope": "https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/gmail.send",
        }
    )
    return {"success": True, "data": {"url": f"https://accounts.google.com/o/oauth2/v2/auth?{params}"}}


@router.delete("/email-settings/smtp/{smtp_id}")
def delete_smtp(smtp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    acc = db.query(SmtpAccount).filter(SmtpAccount.id == smtp_id, SmtpAccount.organization_id == auth.organization_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="SMTP account not found")
    db.delete(acc)
    db.commit()
    return {"success": True}


@router.post("/email-settings/smtp/{smtp_id}/default")
def set_default_smtp(smtp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    db.query(SmtpAccount).filter(SmtpAccount.organization_id == auth.organization_id).update({"is_default": False})
    acc = db.query(SmtpAccount).filter(SmtpAccount.id == smtp_id, SmtpAccount.organization_id == auth.organization_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="SMTP account not found")
    acc.is_default = True
    db.commit()
    return {"success": True, "data": _row(acc, exclude={"encrypted_password"})}


@router.post("/email-settings/smtp/test")
def test_default_smtp(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    acc = (
        db.query(SmtpAccount)
        .filter(SmtpAccount.organization_id == auth.organization_id)
        .order_by(desc(SmtpAccount.is_default))
        .first()
    )
    if not acc:
        raise HTTPException(status_code=404, detail="No SMTP account configured")
    to_email = payload.get("testRecipient") or payload.get("to") or acc.from_email
    try:
        send_with_smtp_account(
            acc,
            to_email=to_email,
            subject="Aminoid AI – SMTP Test",
            text="SMTP test succeeded.",
        )
    except Exception as exc:
        acc.last_tested_at = datetime.now(timezone.utc)
        acc.last_test_succeeded = False
        db.commit()
        raise HTTPException(status_code=400, detail=f"SMTP Failed: {exc}")
    acc.last_tested_at = datetime.now(timezone.utc)
    acc.last_test_succeeded = True
    db.commit()
    return {"success": True}


# ---------------- Tickets, CRM, Analytics, Notifications, Roles, Workflows ----------------


@router.patch("/tickets/{ticket_id}/status")
@router.post("/tickets/{ticket_id}/status")
def update_ticket_status(ticket_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.status = payload.get("status", t.status)
    db.commit()
    return {"success": True, "data": _row(t)}


@router.patch("/tickets/{ticket_id}/assign")
@router.post("/tickets/{ticket_id}/assign")
def assign_ticket(ticket_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.assigned_agent_id = payload.get("assignedAgentId") or payload.get("agentId") or auth.user_id
    db.commit()
    return {"success": True, "data": _row(t)}


@router.get("/tickets/{ticket_id}/timeline")
def ticket_timeline(ticket_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return {"success": True, "data": [{"event": "created", "timestamp": t.created_at.isoformat() if t.created_at else None}]}


@router.get("/channels/meta")
def get_meta_channel_config(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bots = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).all()
    return {
        "success": True,
        "data": {
            "publicBaseUrl": (settings.PUBLIC_BASE_URL or "").rstrip("/"),
            "googleOAuthEnabled": bool(settings.GMAIL_CLIENT_ID or settings.GOOGLE_CLIENT_ID),
            "appConfigured": bool(settings.META_APP_ID and settings.META_APP_SECRET),
            "graphVersion": settings.whatsapp_api_version,
            "whatsappAccounts": [
                {
                    "botId": b.id,
                    "botName": b.name,
                    "whatsappEnabled": b.whatsapp_enabled,
                    "phoneNumberId": b.whatsapp_phone_number_id,
                }
                for b in bots
                if b.whatsapp_enabled or b.whatsapp_phone_number_id
            ],
        },
    }


def _period_bounds(period: str) -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)
    p = (period or "daily").lower()
    days = 1 if p == "daily" else (7 if p == "weekly" else 30)
    return now - timedelta(days=days), now


def _compute_avg_response_minutes(db: Session, org_id: str, since: datetime, channel: str | None = None) -> float | None:
    q = db.query(Conversation).filter(Conversation.organization_id == org_id, Conversation.created_at >= since)
    if channel:
        q = q.filter(Conversation.channel == channel)
    convs = q.order_by(desc(Conversation.created_at)).limit(200).all()
    if not convs:
        return None
    conv_ids = [c.id for c in convs]
    msgs = db.query(Message).filter(Message.conversation_id.in_(conv_ids)).order_by(Message.created_at.asc()).all()
    by_conv: dict[str, list[Message]] = {}
    for m in msgs:
        by_conv.setdefault(m.conversation_id, []).append(m)
    deltas: list[float] = []
    for cid, mlist in by_conv.items():
        first_cust = next((m for m in mlist if m.sender == "customer" and m.created_at), None)
        if not first_cust:
            continue
        first_reply = next(
            (m for m in mlist if m.sender in ("bot", "agent") and m.created_at and m.created_at >= first_cust.created_at),
            None,
        )
        if first_reply:
            diff_min = (first_reply.created_at - first_cust.created_at).total_seconds() / 60.0
            if diff_min >= 0:
                deltas.append(diff_min)
    if not deltas:
        return None
    return round(sum(deltas) / len(deltas), 1)


def _channel_campaign_stats(db: Session, org_id: str, since: datetime) -> dict[str, dict[str, Any]]:
    camps = db.query(Campaign).filter(Campaign.organization_id == org_id).all()
    camp_ids = [c.id for c in camps]
    camp_chan = {c.id: (c.channel or "").lower() for c in camps}
    recips = (
        db.query(CampaignRecipient)
        .filter(CampaignRecipient.campaign_id.in_(camp_ids), CampaignRecipient.created_at >= since)
        .all()
        if camp_ids
        else []
    )
    contacts_count = db.query(func.count(Contact.id)).filter(Contact.organization_id == org_id).scalar() or 0
    stats: dict[str, dict[str, Any]] = {}
    for ch in ("whatsapp", "telegram", "email"):
        ch_camps = [c for c in camps if (c.channel or "").lower() == ch]
        ch_recips = [r for r in recips if camp_chan.get(r.campaign_id) == ch]
        sent = sum(1 for r in ch_recips if r.status in ("sent", "delivered", "read", "replied"))
        delivered = sum(1 for r in ch_recips if r.status in ("delivered", "read", "replied")) if ch == "whatsapp" else None
        read = sum(1 for r in ch_recips if r.status in ("read", "replied")) if ch == "whatsapp" else None
        failed = sum(1 for r in ch_recips if r.status == "failed")
        pending = sum(1 for r in ch_recips if r.status in ("pending", "queued"))
        replied = sum(1 for r in ch_recips if r.status == "replied")
        stats[ch] = {
            "channel": ch,
            "totalContacts": contacts_count,
            "totalCampaigns": len(ch_camps),
            "sent": sent,
            "delivered": delivered,
            "read": read,
            "failed": failed,
            "pending": pending,
            "replied": replied,
            "supportsDeliveryStatus": ch == "whatsapp",
        }
    return stats


@router.get("/analytics/kpis")
def analytics_kpis(
    period: str = Query("daily"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    org_id = auth.organization_id
    since, now = _period_bounds(period)
    total_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.created_at >= since).scalar() or 0
    ai_resolved = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.status == "ai_handled", Conversation.created_at >= since).scalar() or 0
    human_resolved = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["resolved", "closed"]), Ticket.updated_at >= since).scalar() or 0
    open_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["open", "in_progress"])).scalar() or 0
    closed_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status == "closed", Ticket.updated_at >= since).scalar() or 0
    ai_responses = db.query(func.count(AiResponseLog.id)).filter(AiResponseLog.organization_id == org_id, AiResponseLog.created_at >= since).scalar() or 0
    avg_conf = db.query(func.avg(AiResponseLog.confidence_score)).filter(AiResponseLog.organization_id == org_id, AiResponseLog.created_at >= since).scalar()
    avg_csat = db.query(func.avg(Ticket.csat_rating)).filter(Ticket.organization_id == org_id, Ticket.csat_rating != None, Ticket.updated_at >= since).scalar()
    avg_resp_min = _compute_avg_response_minutes(db, org_id, since)

    agents = db.query(User).filter(User.organization_id == org_id).all()
    agent_perf = []
    for ag in agents:
        resolved = (
            db.query(func.count(Ticket.id))
            .filter(Ticket.organization_id == org_id, Ticket.assigned_agent_id == ag.id, Ticket.status.in_(["resolved", "closed"]), Ticket.updated_at >= since)
            .scalar()
            or 0
        )
        if resolved > 0:
            ag_csat = (
                db.query(func.avg(Ticket.csat_rating))
                .filter(Ticket.organization_id == org_id, Ticket.assigned_agent_id == ag.id, Ticket.csat_rating != None)
                .scalar()
            )
            agent_perf.append(
                {
                    "agentId": ag.id,
                    "name": ag.name or ag.email,
                    "ticketsResolved": resolved,
                    "avgResponseTimeMinutes": avg_resp_min,
                    "avgCsat": round(float(ag_csat), 2) if ag_csat is not None else None,
                }
            )

    return {
        "success": True,
        "data": {
            "period": period,
            "periodStart": since.date().isoformat(),
            "periodEnd": now.date().isoformat(),
            "totalConversations": total_convs,
            "aiResolved": ai_resolved,
            "humanResolved": human_resolved,
            "openTickets": open_tickets,
            "closedTickets": closed_tickets,
            "aiResponses": ai_responses,
            "avgResponseTimeMinutes": avg_resp_min,
            "aiAccuracy": round(float(avg_conf) * 100, 1) if avg_conf is not None else None,
            "csat": round(float(avg_csat), 2) if avg_csat is not None else None,
            "agentPerformance": agent_perf,
            "channelCampaigns": _channel_campaign_stats(db, org_id, since),
        },
    }


@router.get("/analytics/dashboard")
def analytics_dashboard_overview(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org_id = auth.organization_id
    since_14 = datetime.now(timezone.utc) - timedelta(days=13)
    total_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id).scalar() or 0
    ai_handled = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.status == "ai_handled").scalar() or 0
    escalated = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.status == "escalated").scalar() or 0
    closed_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.status == "closed").scalar() or 0
    open_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["open", "in_progress"])).scalar() or 0
    closed_tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status == "closed").scalar() or 0
    human_handled = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.status.in_(["resolved", "closed"])).scalar() or 0
    avg_csat = db.query(func.avg(Ticket.csat_rating)).filter(Ticket.organization_id == org_id, Ticket.csat_rating != None).scalar()
    avg_conf = db.query(func.avg(AiResponseLog.confidence_score)).filter(AiResponseLog.organization_id == org_id, AiResponseLog.confidence_score != None).scalar()

    closed_t_rows = db.query(Ticket).filter(Ticket.organization_id == org_id, Ticket.status == "closed").limit(500).all()
    avg_res_min = (
        round(sum((t.updated_at - t.created_at).total_seconds() / 60.0 for t in closed_t_rows if t.created_at and t.updated_at) / len(closed_t_rows), 1)
        if closed_t_rows
        else None
    )

    conv_by_day = {
        str(r.day): int(r.count)
        for r in db.query(func.date(Conversation.created_at).label("day"), func.count(Conversation.id).label("count"))
        .filter(Conversation.organization_id == org_id, Conversation.created_at >= since_14)
        .group_by(func.date(Conversation.created_at))
        .all()
    }
    trend = []
    for i in range(14):
        d = (since_14 + timedelta(days=i)).date().isoformat()
        trend.append({"date": d, "count": conv_by_day.get(d, 0)})

    all_tickets = db.query(Ticket).filter(Ticket.organization_id == org_id).all()
    t_status: dict[str, int] = {}
    t_priority: dict[str, int] = {}
    for t in all_tickets:
        t_status[t.status] = t_status.get(t.status, 0) + 1
        t_priority[t.priority] = t_priority.get(t.priority, 0) + 1

    chan_rows = db.query(Conversation.channel, func.count(Conversation.id)).filter(Conversation.organization_id == org_id).group_by(Conversation.channel).all()
    channel_dist = [{"channel": ch, "count": int(cnt)} for ch, cnt in chan_rows]
    resp_times = [{"channel": ch, "avgResponseTimeMinutes": _compute_avg_response_minutes(db, org_id, datetime(2000, 1, 1, tzinfo=timezone.utc), ch)} for ch, _ in chan_rows]

    convs_rec = db.query(Conversation).filter(Conversation.organization_id == org_id).order_by(desc(Conversation.last_message_at)).limit(5).all()
    cust_ids = [c.customer_id for c in convs_rec if c.customer_id]
    cust_map = {c.id: c.name for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    t_rec = db.query(Ticket).filter(Ticket.organization_id == org_id).order_by(desc(Ticket.created_at)).limit(5).all()
    ai_rec = db.query(AiResponseLog).filter(AiResponseLog.organization_id == org_id).order_by(desc(AiResponseLog.created_at)).limit(5).all()
    bot_map = {b.id: b.name for b in db.query(BusinessBot).filter(BusinessBot.organization_id == org_id).all()}
    camp_rec = db.query(Campaign).filter(Campaign.organization_id == org_id, Campaign.status == "completed", Campaign.completed_at != None).order_by(desc(Campaign.completed_at)).limit(5).all()

    return {
        "success": True,
        "data": {
            "kpis": {
                "totalConversations": total_convs,
                "aiHandled": ai_handled,
                "humanHandled": human_handled,
                "escalated": escalated,
                "openTickets": open_tickets,
                "closedTickets": closed_tickets,
                "resolutionRate": round((ai_handled + closed_convs) / total_convs, 3) if total_convs > 0 else 0,
                "csat": round(float(avg_csat), 1) if avg_csat is not None else None,
                "avgResolutionTimeMinutes": avg_res_min,
                "aiAccuracyRate": round(float(avg_conf), 3) if avg_conf is not None else None,
            },
            "charts": {
                "conversationTrend": trend,
                "aiVsHuman": {"aiHandled": ai_handled, "humanHandled": human_handled},
                "ticketStatus": t_status,
                "ticketPriority": t_priority,
                "channelDistribution": channel_dist,
                "responseTime": resp_times,
            },
            "recent": {
                "conversations": [
                    {
                        "id": c.id,
                        "channel": c.channel,
                        "status": c.status,
                        "customerName": cust_map.get(c.customer_id),
                        "lastMessageAt": (c.last_message_at or c.created_at).isoformat() if (c.last_message_at or c.created_at) else "",
                    }
                    for c in convs_rec
                ],
                "tickets": [
                    {"id": t.id, "subject": t.subject, "status": t.status, "priority": t.priority, "createdAt": t.created_at.isoformat() if t.created_at else ""}
                    for t in t_rec
                ],
                "aiActions": [
                    {
                        "id": a.id,
                        "botName": bot_map.get(a.bot_id, "AI Bot"),
                        "query": a.query or "",
                        "responsePreview": (a.response[:140] + "…") if a.response and len(a.response) > 140 else (a.response or ""),
                        "createdAt": a.created_at.isoformat() if a.created_at else "",
                    }
                    for a in ai_rec
                ],
                "campaigns": [
                    {"id": c.id, "name": c.name, "totalRecipients": c.total_recipients, "completedAt": c.completed_at.isoformat() if c.completed_at else ""}
                    for c in camp_rec
                ],
            },
        },
    }


@router.get("/analytics/timeseries")
def analytics_timeseries(
    days: int = Query(30, ge=1, le=365),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    daily_rows = (
        db.query(func.date(Conversation.created_at).label("day"), func.count(Conversation.id).label("count"))
        .filter(Conversation.organization_id == auth.organization_id, Conversation.created_at >= since)
        .group_by(func.date(Conversation.created_at))
        .all()
    )
    by_day = {str(r.day): int(r.count) for r in daily_rows}
    out = []
    for i in range(days):
        d = (since + timedelta(days=i)).date().isoformat()
        out.append({"date": d, "count": by_day.get(d, 0)})
    return {"success": True, "data": out}


def _build_period_report(db: Session, org_id: str, period: str) -> dict[str, Any]:
    since, now = _period_bounds(period)
    convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id, Conversation.created_at >= since).scalar() or 0
    resolved = (
        db.query(func.count(Conversation.id))
        .filter(Conversation.organization_id == org_id, Conversation.status.in_(["ai_handled", "closed", "resolved"]), Conversation.created_at >= since)
        .scalar()
        or 0
    )
    tickets = db.query(func.count(Ticket.id)).filter(Ticket.organization_id == org_id, Ticket.created_at >= since).scalar() or 0
    avg_conf = (
        db.query(func.avg(AiResponseLog.confidence_score))
        .filter(AiResponseLog.organization_id == org_id, AiResponseLog.created_at >= since)
        .scalar()
    )
    return {
        "id": f"{period}_{since.date().isoformat()}",
        "period": period,
        "periodStart": since.date().isoformat(),
        "periodEnd": now.date().isoformat(),
        "data": {
            "totalConversations": convs,
            "resolvedConversations": resolved,
            "totalTickets": tickets,
            "aiAccuracy": round(float(avg_conf) * 100, 1) if avg_conf is not None else None,
        },
        "createdAt": now.isoformat(),
    }


def _build_pdf_bytes(title: str, rows: list[tuple[str, str]]) -> bytes:
    lines = [title, "-" * 48] + [f"{k}: {v}" for k, v in rows]
    escaped = []
    y = 760
    for idx, line in enumerate(lines[:38]):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        escaped.append(f"BT /F1 {13 if idx == 0 else 10} Tf 50 {y} Td ({safe}) Tj ET")
        y -= 18
    stream = "\n".join(escaped).encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _export_rows_response(title: str, filename_base: str, fmt: str, rows: list[tuple[str, str]]) -> Response:
    f_low = fmt.lower()
    if f_low in ("excel", "xlsx"):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Report"
        ws.append(["Metric", "Value"])
        for k, v in rows:
            ws.append([k, v])
        buf = io.BytesIO()
        wb.save(buf)
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.xlsx"'},
        )
    if f_low == "pdf":
        pdf_bytes = _build_pdf_bytes(title, rows)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.pdf"'},
        )
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Metric", "Value"])
    for k, v in rows:
        w.writerow([k, v])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename_base}.csv"'},
    )


@router.get("/analytics/reports")
def analytics_reports(
    period: str = Query("daily"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    return {"success": True, "data": [_build_period_report(db, auth.organization_id, period)]}


@router.post("/analytics/reports/generate")
def generate_analytics_report(
    payload: dict[str, Any] | None = None,
    period: str = Query("daily"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    target_period = ((payload or {}).get("period") or period or "daily").lower()
    return {"success": True, "data": _build_period_report(db, auth.organization_id, target_period)}


@router.get("/analytics/reports/{report_type}")
def typed_analytics_report(
    report_type: str,
    period: str = Query("monthly"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    org_id = auth.organization_id
    since, now = _period_bounds(period)
    rt = report_type.lower()
    if rt == "tickets":
        rows = db.query(Ticket).filter(Ticket.organization_id == org_id, Ticket.created_at >= since).all()
        by_status: dict[str, int] = {}
        by_priority: dict[str, int] = {}
        by_dept: dict[str, int] = {}
        dept_map = {d.id: d.name for d in db.query(Department).filter(Department.organization_id == org_id).all()}
        user_dept = {u.id: u.department_id for u in db.query(User).filter(User.organization_id == org_id).all()}
        res_hours: list[float] = []
        for t in rows:
            by_status[t.status] = by_status.get(t.status, 0) + 1
            by_priority[t.priority] = by_priority.get(t.priority, 0) + 1
            did = user_dept.get(t.assigned_agent_id) if t.assigned_agent_id else None
            dname = dept_map.get(did, "Unassigned") if did else "Unassigned"
            by_dept[dname] = by_dept.get(dname, 0) + 1
            end_ts = t.updated_at if t.status in ("resolved", "closed") else None
            if end_ts and t.created_at:
                res_hours.append(max(0.0, (end_ts - t.created_at).total_seconds() / 3600.0))
        report_payload: Any = {
            "totalTickets": len(rows),
            "avgResolutionTimeHours": round(sum(res_hours) / len(res_hours), 1) if res_hours else None,
            "byStatus": by_status,
            "byPriority": by_priority,
            "byDepartment": by_dept,
        }
    elif rt == "sla":
        rows = db.query(Ticket).filter(Ticket.organization_id == org_id, Ticket.created_at >= since, Ticket.sla_due_at != None).all()
        total = len(rows)
        breaches_by_priority: dict[str, int] = {}
        breached = 0
        for t in rows:
            due = t.sla_due_at.replace(tzinfo=timezone.utc) if t.sla_due_at.tzinfo is None else t.sla_due_at
            comp = (t.updated_at if t.status in ("resolved", "closed") and t.updated_at else now)
            comp = comp.replace(tzinfo=timezone.utc) if comp.tzinfo is None else comp
            if comp > due:
                breached += 1
                breaches_by_priority[t.priority] = breaches_by_priority.get(t.priority, 0) + 1
        met = max(0, total - breached)
        report_payload = {
            "totalTickets": total,
            "totalTicketsWithSla": total,
            "slaMet": met,
            "slaBreached": breached,
            "breachedCount": breached,
            "complianceRate": round((met / total) * 100, 1) if total > 0 else 100.0,
            "breachesByPriority": breaches_by_priority,
        }
    elif rt == "channels":
        convs = db.query(Conversation).filter(Conversation.organization_id == org_id, Conversation.created_at >= since).all()
        camp_stats = _channel_campaign_stats(db, org_id, since)
        channels_out = []
        for ch in ("whatsapp", "telegram", "email", "website"):
            ch_convs = [c for c in convs if (c.channel or "").lower() == ch]
            cs = camp_stats.get(ch, {})
            channels_out.append({
                "channel": ch,
                "totalConversations": len(ch_convs),
                "aiResolved": sum(1 for c in ch_convs if c.status == "ai_handled"),
                "escalated": sum(1 for c in ch_convs if c.status == "escalated"),
                "avgResponseTimeMinutes": _compute_avg_response_minutes(db, org_id, since, ch),
                **cs,
            })
        report_payload = channels_out
    else:
        raise HTTPException(status_code=404, detail=f"Unknown report type: {report_type}")

    return {
        "success": True,
        "data": {
            "type": rt,
            "period": period,
            "periodStart": since.date().isoformat(),
            "periodEnd": now.date().isoformat(),
            "report": report_payload,
        },
    }


@router.get("/analytics/reports/{report_type}/export/{fmt}")
def export_typed_analytics_report(
    report_type: str,
    fmt: str,
    period: str = Query("monthly"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    res = typed_analytics_report(report_type, period, auth, db)["data"]["report"]
    rows: list[tuple[str, str]] = []
    if report_type.lower() == "channels":
        for ch in (res if isinstance(res, list) else res.get("channels", [])):
            rows.append((f"{ch['channel']} conversations", str(ch.get("totalConversations", 0))))
            rows.append((f"{ch['channel']} AI resolved", str(ch.get("aiResolved", 0))))
            rows.append((f"{ch['channel']} escalated", str(ch.get("escalated", 0))))
    else:
        for k, v in res.items():
            rows.append((str(k), str(v)))
    return _export_rows_response(f"{report_type.title()} Report ({period})", f"{report_type}-{period}-report", fmt, rows)


@router.get("/analytics/export/{fmt}")
def export_analytics_report(
    fmt: str,
    period: str = Query("daily"),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    report = _build_period_report(db, auth.organization_id, period)
    metrics = report.get("data") or {}
    rows = [(str(k), str(v if v is not None else "N/A")) for k, v in metrics.items()]
    return _export_rows_response(f"Auto Resolution {period.title()} Report", f"{period}-report", fmt, rows)


@router.delete("/channels/gmail/{bot_id}")
def disconnect_gmail(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot.gmail_refresh_token = None
    bot.gmail_email_address = None
    bot.gmail_history_id = None
    if not bot.smtp_host:
        bot.email_enabled = False
    db.commit()
    return {"success": True, "data": {"botId": bot.id, "gmailConnected": False}}


@router.post("/notifications/read-all")
def read_all_notifications(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    db.query(Notification).filter(Notification.organization_id == auth.organization_id, Notification.user_id == auth.user_id).update({"is_read": True})
    db.commit()
    return {"success": True}


@router.get("/roles/permissions")
def list_permissions():
    return {"success": True, "data": ["bots:read", "bots:write", "conversations:read", "conversations:reply", "tickets:manage", "kb:manage", "crm:manage", "admin:manage"]}


@router.delete("/roles/{role_id}")
def delete_role(role_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    r = db.query(Role).filter(Role.id == role_id, Role.organization_id == auth.organization_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Role not found")
    db.delete(r)
    db.commit()
    return {"success": True}


@router.delete("/workflows/{wf_id}")
def delete_workflow(wf_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    w = db.query(Workflow).filter(Workflow.id == wf_id, Workflow.organization_id == auth.organization_id).first()
    if not w:
        raise HTTPException(status_code=404, detail="Workflow not found")
    db.delete(w)
    db.commit()
    return {"success": True}


@router.put("/leads/{lead_id}")
@router.patch("/leads/{lead_id}")
def update_lead(lead_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    for f in ["first_name", "last_name", "email", "phone", "company_name", "status", "priority"]:
        if f in payload:
            setattr(lead, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(lead)}


@router.delete("/leads/{lead_id}")
def delete_lead(lead_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    db.delete(lead)
    db.commit()
    return {"success": True}


@router.get("/companies/dashboard")
@router.get("/opportunities/dashboard")
def crm_dashboards(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org_id = auth.organization_id
    return {
        "success": True,
        "data": {
            "companies": db.query(func.count(Company.id)).filter(Company.organization_id == org_id).scalar() or 0,
            "leads": db.query(func.count(Lead.id)).filter(Lead.organization_id == org_id).scalar() or 0,
            "opportunities": db.query(func.count(Opportunity.id)).filter(Opportunity.organization_id == org_id).scalar() or 0,
        },
    }


@router.delete("/contacts/{contact_id}")
def delete_contact(contact_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Contact).filter(Contact.id == contact_id, Contact.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    db.delete(c)
    db.commit()
    return {"success": True}


def _campaign_dto(db: Session, c: Campaign) -> dict[str, Any]:
    bot = db.query(BusinessBot).filter(BusinessBot.id == c.bot_id).first() if c.bot_id else None
    grp = db.query(ContactGroup).filter(ContactGroup.id == c.contact_group_id).first() if c.contact_group_id else None
    return {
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


def _render_template(tpl: str, contact: Contact) -> str:
    return (
        (tpl or "")
        .replace("{{firstName}}", contact.first_name or "")
        .replace("{{lastName}}", contact.last_name or "")
        .replace("{{email}}", contact.email or "")
        .replace("{{phone}}", contact.phone or "")
    )


def execute_campaign_send(db: Session, camp: Campaign, retry_only: bool = False) -> dict[str, Any]:
    import asyncio

    if camp.status == "sending" and not retry_only:
        return {"skipped": True, "reason": "Campaign is already sending"}

    target_statuses = ["failed"] if retry_only else ["pending"]
    recips = (
        db.query(CampaignRecipient)
        .filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status.in_(target_statuses))
        .all()
    )
    if not recips and not retry_only:
        # Populate recipients from contact_group_id if not yet populated
        if camp.contact_group_id:
            member_ids = [
                m.contact_id
                for m in db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == camp.contact_group_id).all()
            ]
            contacts = db.query(Contact).filter(Contact.organization_id == camp.organization_id, Contact.id.in_(member_ids)).all() if member_ids else []
        else:
            contacts = db.query(Contact).filter(Contact.organization_id == camp.organization_id).all()
        for ct in contacts:
            r = CampaignRecipient(campaign_id=camp.id, contact_id=ct.id, status="pending")
            db.add(r)
            recips.append(r)
        camp.total_recipients = len(recips)
        db.flush()

    camp.status = "sending"
    camp.started_at = camp.started_at or datetime.now(timezone.utc)
    db.commit()

    channel = (camp.channel or "email").lower()
    bot = db.query(BusinessBot).filter(BusinessBot.id == camp.bot_id).first() if camp.bot_id else None
    smtp_acc = None
    if channel == "email":
        smtp_acc = (
            db.query(SmtpAccount)
            .filter(SmtpAccount.organization_id == camp.organization_id)
            .order_by(desc(SmtpAccount.is_default))
            .first()
        )

    sent_now, failed_now = 0, 0
    for r in recips:
        contact = db.query(Contact).filter(Contact.id == r.contact_id).first()
        if not contact:
            r.status = "failed"
            r.error_message = "Contact record missing"
            failed_now += 1
            continue
        body = _render_template(camp.message_template, contact)
        try:
            if channel == "email":
                if not smtp_acc:
                    raise ValueError("No SMTP/Gmail sending account configured for this organization")
                if not contact.email:
                    raise ValueError("Recipient has no email address")
                subject = _render_template(camp.email_subject or camp.name, contact)
                msg_id = send_with_smtp_account(smtp_acc, to_email=contact.email, subject=subject, text=body)
                r.external_message_id = msg_id
                r.status = "sent"
                r.sent_at = datetime.now(timezone.utc)
                r.error_message = None
                sent_now += 1
            elif channel == "whatsapp":
                phone_id = (bot.whatsapp_phone_number_id if bot else None) or settings.WHATSAPP_PHONE_NUMBER_ID
                wa_token = (decrypt_token(bot.whatsapp_access_token) if bot and bot.whatsapp_access_token else None) or settings.WHATSAPP_ACCESS_TOKEN
                if not phone_id or not wa_token:
                    raise ValueError("WhatsApp Business Phone Number ID or access token is not configured on selected bot")
                if not contact.phone:
                    raise ValueError("Recipient has no phone number")
                tpl_name = (body or "").strip()
                if tpl_name.startswith("template:"):
                    parts = tpl_name.split(":", 2)
                    t_name = parts[1].strip() or "hello_world"
                    t_lang = parts[2].strip() if len(parts) > 2 and parts[2].strip() else "en_US"
                    wa_res = send_wa_template(phone_id, wa_token, contact.phone, t_name, t_lang)
                else:
                    wa_res = send_text_message(phone_id, wa_token, contact.phone, body)
                if not wa_res.get("ok"):
                    raise ValueError(wa_res.get("error") or "WhatsApp Cloud API send failed")
                r.external_message_id = wa_res.get("messageId")
                r.status = "sent"
                r.sent_at = datetime.now(timezone.utc)
                r.error_message = None
                sent_now += 1
            elif channel == "telegram":
                if not bot or not bot.telegram_bot_token:
                    raise ValueError("Telegram bot token is not configured on selected bot")
                tg_token = decrypt_token(bot.telegram_bot_token)
                cf = contact.custom_fields if isinstance(contact.custom_fields, dict) else {}
                chat_id = cf.get("telegramChatId")
                if not chat_id:
                    raise ValueError("Telegram Chat ID unavailable")
                if cf.get("telegramBlocked"):
                    raise ValueError("Recipient blocked the Telegram bot")
                tg_res = send_message_detailed(tg_token, str(chat_id), body)
                if not tg_res.get("ok"):
                    err_str = tg_res.get("error") or "Telegram send failed"
                    if "blocked" in err_str.lower() or "403" in err_str:
                        cf_new = dict(cf)
                        cf_new["telegramBlocked"] = True
                        contact.custom_fields = cf_new
                        flag_modified(contact, "custom_fields")
                    raise ValueError(err_str)
                msg_id = str((tg_res.get("result") or {}).get("message_id") or "")
                r.external_message_id = msg_id
                r.status = "sent"
                r.sent_at = datetime.now(timezone.utc)
                r.error_message = None
                sent_now += 1
                cust = (
                    db.query(Customer)
                    .filter(Customer.organization_id == camp.organization_id, Customer.channel == "telegram", Customer.channel_user_id == str(chat_id))
                    .first()
                )
                if cust:
                    conv = (
                        db.query(Conversation)
                        .filter(Conversation.organization_id == camp.organization_id, Conversation.bot_id == bot.id, Conversation.customer_id == cust.id, Conversation.status != "closed")
                        .order_by(desc(Conversation.last_message_at))
                        .first()
                    )
                    if not conv:
                        conv = Conversation(
                            organization_id=camp.organization_id,
                            bot_id=bot.id,
                            customer_id=cust.id,
                            channel="telegram",
                            status="ai_handled",
                            last_message_at=datetime.now(timezone.utc),
                        )
                        db.add(conv)
                        db.flush()
                    db.add(Message(conversation_id=conv.id, sender="ai", content=f"[Campaign: {camp.name}] {body}", external_id=msg_id or None, status="sent"))
                    conv.last_message_at = datetime.now(timezone.utc)
            else:
                raise ValueError(f"Unsupported campaign channel: {channel}")
        except Exception as exc:
            r.status = "failed"
            r.retry_count = (r.retry_count or 0) + 1
            r.error_message = str(exc)[:490]
            failed_now += 1

    db.flush()
    camp.sent_count = db.query(func.count(CampaignRecipient.id)).filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status.in_(["sent", "delivered", "read", "replied"])).scalar() or 0
    camp.failed_count = db.query(func.count(CampaignRecipient.id)).filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status == "failed").scalar() or 0
    camp.completed_at = datetime.now(timezone.utc)
    if camp.sent_count > 0 and camp.failed_count == 0:
        camp.status = "completed"
    elif camp.sent_count > 0 and camp.failed_count > 0:
        camp.status = "partially_completed"
    elif camp.failed_count > 0:
        camp.status = "failed"
    else:
        camp.status = "completed"
    db.commit()
    db.refresh(camp)
    emit_realtime(
        "campaign_updated",
        {"campaignId": camp.id, "status": camp.status, "sentCount": camp.sent_count, "failedCount": camp.failed_count},
        organization_id=camp.organization_id,
    )
    return {"sent": sent_now, "failed": failed_now, "status": camp.status}


@router.post("/campaigns/{campaign_id}/send")
def send_campaign(campaign_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == campaign_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    res = execute_campaign_send(db, camp, retry_only=False)
    return {"success": True, "data": {**_campaign_dto(db, camp), "execution": res}}


@router.post("/campaigns/{campaign_id}/retry-failed")
def retry_failed_campaign(campaign_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == campaign_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    res = execute_campaign_send(db, camp, retry_only=True)
    return {"success": True, "data": {**_campaign_dto(db, camp), "execution": res}}


@router.get("/campaigns/{campaign_id}/recipients")
def list_campaign_recipients(
    campaign_id: str,
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    camp = db.query(Campaign).filter(Campaign.id == campaign_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    q = db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id == camp.id)
    if status:
        q = q.filter(CampaignRecipient.status == status)
    total = q.count()
    rows = q.offset((page - 1) * pageSize).limit(pageSize).all()
    items = []
    for r in rows:
        ct = db.query(Contact).filter(Contact.id == r.contact_id).first()
        items.append(
            {
                "id": r.id,
                "status": r.status,
                "errorMessage": r.error_message,
                "sentAt": r.sent_at.isoformat() if r.sent_at else None,
                "deliveredAt": r.delivered_at.isoformat() if r.delivered_at else None,
                "readAt": r.read_at.isoformat() if r.read_at else None,
                "repliedAt": r.replied_at.isoformat() if r.replied_at else None,
                "Contact": {
                    "id": ct.id,
                    "firstName": ct.first_name,
                    "lastName": ct.last_name,
                    "phone": ct.phone,
                    "email": ct.email,
                }
                if ct
                else None,
            }
        )
    return {"success": True, "data": {"recipients": items, "total": total, "page": page, "pageSize": pageSize}}


# ---------------- Admin & SuperAdmin ----------------


def _org_dto(org: Organization, db: Session) -> dict[str, Any]:
    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    u_cnt = db.query(func.count(User.id)).filter(User.organization_id == org.id).scalar() or 0
    b_cnt = db.query(func.count(BusinessBot.id)).filter(BusinessBot.organization_id == org.id).scalar() or 0
    kb_cnt = db.query(func.count(KnowledgeBaseDoc.id)).filter(KnowledgeBaseDoc.organization_id == org.id).scalar() or 0
    c_month = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org.id, Conversation.created_at >= month_start).scalar() or 0
    c_total = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org.id).scalar() or 0
    return {
        "id": org.id,
        "name": org.name,
        "slug": org.slug,
        "ownerEmail": org.owner_email,
        "owner_email": org.owner_email,
        "plan": org.plan,
        "isActive": bool(org.is_active),
        "is_active": bool(org.is_active),
        "timezone": org.timezone,
        "userCount": u_cnt,
        "botCount": b_cnt,
        "conversationCount": c_total,
        "usage": {
            "users": u_cnt,
            "bots": b_cnt,
            "knowledgeBaseEntries": kb_cnt,
            "conversationsThisMonth": c_month,
        },
        "createdAt": org.created_at.isoformat() if org.created_at else None,
        "updatedAt": org.updated_at.isoformat() if org.updated_at else None,
    }


def _plan_dto(p: Plan) -> dict[str, Any]:
    return {
        "id": p.id,
        "key": p.key,
        "name": p.name,
        "description": p.description,
        "priceUsd": float(p.price_usd or 0),
        "price_usd": float(p.price_usd or 0),
        "maxUsers": p.max_users,
        "maxBots": p.max_bots,
        "maxKnowledgeBaseEntries": p.max_knowledge_base_entries,
        "maxConversationsPerMonth": p.max_conversations_per_month,
        "isCustom": bool(p.is_custom),
        "isActive": bool(p.is_active),
        "createdAt": p.created_at.isoformat() if p.created_at else None,
    }


@router.get("/admin/organizations")
def admin_orgs(
    search: str | None = Query(None),
    status: str | None = Query(None),
    plan: str | None = Query(None),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    q = db.query(Organization)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter((Organization.name.ilike(like)) | (Organization.owner_email.ilike(like)) | (Organization.slug.ilike(like)))
    if status == "active":
        q = q.filter(Organization.is_active == True)
    elif status == "suspended":
        q = q.filter(Organization.is_active == False)
    if plan and plan != "all":
        q = q.filter(Organization.plan == plan)
    rows = q.order_by(desc(Organization.created_at)).all()
    return {"success": True, "data": [_org_dto(o, db) for o in rows]}


@router.post("/admin/organizations", status_code=201)
def admin_create_org(
    payload: dict[str, Any],
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    org_name = (payload.get("organizationName") or payload.get("name") or "").strip()
    owner_name = (payload.get("ownerName") or org_name or "Owner").strip()
    owner_email = (payload.get("ownerEmail") or payload.get("owner_email") or "").strip().lower()
    password = (payload.get("password") or "").strip()
    plan_key = (payload.get("plan") or "free").strip()
    if not org_name or not owner_email or not password:
        raise HTTPException(status_code=400, detail="organizationName, ownerEmail, and password are required")
    if db.query(User).filter(User.email == owner_email).first():
        raise HTTPException(status_code=409, detail="Owner email already exists")

    slug_base = re.sub(r"[^a-z0-9]+", "-", org_name.lower()).strip("-") or "org"
    slug = f"{slug_base}-{int(datetime.now(timezone.utc).timestamp())}"
    org = Organization(name=org_name, slug=slug, owner_email=owner_email, plan=plan_key, is_active=True)
    db.add(org)
    db.flush()

    owner = User(
        organization_id=org.id,
        name=owner_name,
        email=owner_email,
        password=hash_password(password),
        role="org_admin",
        is_active=True,
    )
    db.add(owner)
    db.add(Subscription(organization_id=org.id, plan_key=plan_key, status="active", current_period_start=datetime.now(timezone.utc)))
    db.commit()
    db.refresh(org)
    return {"success": True, "data": _org_dto(org, db)}


@router.patch("/admin/organizations/{org_id}")
@router.put("/admin/organizations/{org_id}")
def admin_update_org(
    org_id: str,
    payload: dict[str, Any],
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    if "name" in payload and payload["name"]:
        org.name = str(payload["name"]).strip()
    if "plan" in payload and payload["plan"]:
        org.plan = str(payload["plan"]).strip()
        sub = db.query(Subscription).filter(Subscription.organization_id == org.id).first()
        if sub:
            sub.plan_key = org.plan
    if "isActive" in payload:
        org.is_active = bool(payload["isActive"])
    elif "is_active" in payload:
        org.is_active = bool(payload["is_active"])
    if "ownerEmail" in payload or "owner_email" in payload:
        org.owner_email = str(payload.get("ownerEmail") or payload.get("owner_email")).strip().lower()
    if "timezone" in payload and payload["timezone"]:
        org.timezone = str(payload["timezone"]).strip()
    db.commit()
    db.refresh(org)
    return {"success": True, "data": _org_dto(org, db)}


@router.delete("/admin/organizations/{org_id}")
def admin_delete_org(
    org_id: str,
    auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    if org_id == auth.organization_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own active organization")
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    user_count = db.query(func.count(User.id)).filter(User.organization_id == org_id).scalar() or 0
    if user_count > 0:
        org.is_active = False
        db.commit()
        return {"success": True, "data": {"id": org_id, "archived": True, "message": "Organization deactivated to preserve user data"}}
    db.delete(org)
    db.commit()
    return {"success": True, "data": {"id": org_id}}


@router.get("/admin/plans")
def admin_plans(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    return {"success": True, "data": [_plan_dto(p) for p in db.query(Plan).order_by(Plan.price_usd.asc()).all()]}


@router.post("/admin/plans", status_code=201)
def admin_create_plan(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    key = (payload.get("key") or "").strip().lower()
    name = (payload.get("name") or "").strip()
    if not key or not name:
        raise HTTPException(status_code=400, detail="key and name are required")
    if db.query(Plan).filter(Plan.key == key).first():
        raise HTTPException(status_code=409, detail="Plan key already exists")
    p = Plan(
        key=key,
        name=name,
        description=payload.get("description"),
        price_usd=float(payload.get("priceUsd") if payload.get("priceUsd") is not None else (payload.get("price_usd") or 0)),
        max_users=payload.get("maxUsers") or payload.get("max_users"),
        max_bots=payload.get("maxBots") or payload.get("max_bots"),
        max_knowledge_base_entries=payload.get("maxKnowledgeBaseEntries") or payload.get("max_knowledge_base_entries"),
        max_conversations_per_month=payload.get("maxConversationsPerMonth") or payload.get("max_conversations_per_month"),
        is_custom=bool(payload.get("isCustom", False)),
        is_active=bool(payload.get("isActive", True)),
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return {"success": True, "data": _plan_dto(p)}


@router.patch("/admin/plans/{plan_id}")
def admin_update_plan(plan_id: str, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    p = db.query(Plan).filter(Plan.id == plan_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Plan not found")
    mapping = {
        "name": "name",
        "description": "description",
        "priceUsd": "price_usd",
        "price_usd": "price_usd",
        "maxUsers": "max_users",
        "maxBots": "max_bots",
        "maxKnowledgeBaseEntries": "max_knowledge_base_entries",
        "maxConversationsPerMonth": "max_conversations_per_month",
        "isCustom": "is_custom",
        "isActive": "is_active",
    }
    for k, attr in mapping.items():
        if k in payload:
            setattr(p, attr, payload[k])
    db.commit()
    db.refresh(p)
    return {"success": True, "data": _plan_dto(p)}


@router.delete("/admin/plans/{plan_id}")
def admin_delete_plan(plan_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    p = db.query(Plan).filter(Plan.id == plan_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Plan not found")
    db.delete(p)
    db.commit()
    return {"success": True, "data": {"id": plan_id}}


@router.get("/admin/tickets")
def admin_tickets(
    status: str | None = Query(None),
    priority: str | None = Query(None),
    organizationId: str | None = Query(None),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    q = db.query(Ticket)
    if status and status != "all":
        q = q.filter(Ticket.status == status)
    if priority and priority != "all":
        q = q.filter(Ticket.priority == priority)
    if organizationId:
        q = q.filter(Ticket.organization_id == organizationId)
    rows = q.order_by(desc(Ticket.created_at)).limit(100).all()
    org_map = {o.id: o.name for o in db.query(Organization).all()}
    out = []
    for t in rows:
        d = _row(t)
        d["organizationId"] = t.organization_id
        d["organizationName"] = org_map.get(t.organization_id)
        d["createdAt"] = t.created_at.isoformat() if t.created_at else None
        out.append(d)
    return {"success": True, "data": out}


@router.get("/admin/tickets/{ticket_id}")
def admin_get_ticket(ticket_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    d = _row(t)
    org = db.query(Organization).filter(Organization.id == t.organization_id).first()
    d["organizationName"] = org.name if org else None
    return {"success": True, "data": d}


@router.patch("/admin/tickets/{ticket_id}/status")
def admin_update_ticket_status(ticket_id: str, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    new_status = payload.get("status")
    if new_status not in ("open", "in_progress", "resolved", "closed"):
        raise HTTPException(status_code=400, detail="Invalid ticket status")
    t.status = new_status
    if new_status == "resolved":
        t.resolved_at = datetime.now(timezone.utc)
    elif new_status == "closed":
        t.closed_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "data": _row(t)}


@router.patch("/admin/tickets/{ticket_id}/assign")
def admin_assign_ticket(ticket_id: str, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.assigned_agent_id = payload.get("agentId") or payload.get("assigned_agent_id")
    if t.status == "open":
        t.status = "in_progress"
    db.commit()
    return {"success": True, "data": _row(t)}


@router.post("/admin/tickets/{ticket_id}/escalate")
def admin_escalate_ticket(ticket_id: str, payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.priority = "urgent"
    t.status = "in_progress"
    db.commit()
    return {"success": True, "data": _row(t)}


@router.get("/admin/audit-logs")
@router.get("/superadmin/audit-logs")
def admin_audit_logs(
    organizationId: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    q = db.query(AuditLog)
    if organizationId:
        q = q.filter(AuditLog.organization_id == organizationId)
    rows = q.order_by(desc(AuditLog.created_at)).limit(limit).all()
    org_map = {o.id: o.name for o in db.query(Organization).all()}
    user_map = {u.id: {"id": u.id, "name": u.name, "email": u.email} for u in db.query(User).all()}
    out = []
    for a in rows:
        out.append({
            "id": a.id,
            "organizationId": a.organization_id,
            "Organization": {"id": a.organization_id, "name": org_map.get(a.organization_id, "Organization")},
            "userId": a.user_id,
            "User": user_map.get(a.user_id) if a.user_id else None,
            "action": a.action,
            "entityType": a.entity_type,
            "entityId": a.entity_id,
            "metadata": a.metadata_,
            "ipAddress": a.ip_address,
            "createdAt": a.created_at.isoformat() if a.created_at else None,
        })
    return {"success": True, "data": out}


@router.get("/admin/channels")
def admin_channels(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    bots = db.query(BusinessBot).all()
    org_map = {o.id: o.name for o in db.query(Organization).all()}
    items: list[dict[str, Any]] = []
    for b in bots:
        org_name = org_map.get(b.organization_id, "Organization")
        for ch_type, enabled, connected, webhook_cfg, ident, last_act in [
            ("whatsapp", bool(b.whatsapp_enabled), bool(b.whatsapp_enabled and b.whatsapp_access_token and b.whatsapp_phone_number_id), bool(b.whatsapp_webhook_verify_token), b.whatsapp_phone_number_id, b.updated_at),
            ("telegram", bool(b.telegram_enabled), bool(b.telegram_enabled and b.telegram_bot_token), bool(b.telegram_webhook_configured), b.name, b.updated_at),
            ("email", bool(b.email_enabled), bool(b.email_enabled and (b.smtp_host or b.gmail_refresh_token or b.email_address)), None, b.email_address or b.gmail_email_address or b.smtp_user, b.last_email_sync_at or b.updated_at),
        ]:
            if enabled or connected:
                items.append({
                    "id": f"{b.id}:{ch_type}",
                    "organizationId": b.organization_id,
                    "organizationName": org_name,
                    "botName": b.name,
                    "channelType": ch_type,
                    "enabled": enabled,
                    "connected": connected,
                    "webhookConfigured": webhook_cfg,
                    "identifier": ident,
                    "lastActivityAt": last_act.isoformat() if last_act else None,
                })
    return {"success": True, "data": items}


@router.get("/admin/integrations/platforms")
def admin_platform_integrations(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(PlatformIntegration).all()
    return {"success": True, "data": [_row(r, exclude={"client_secret_encrypted", "api_key_encrypted", "api_secret_encrypted"}) for r in rows]}


@router.get("/superadmin/stats")
@router.get("/superadmin/analytics")
def superadmin_stats(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    total_orgs = db.query(func.count(Organization.id)).scalar() or 0
    active_orgs = db.query(func.count(Organization.id)).filter(Organization.is_active == True).scalar() or 0
    total_users = db.query(func.count(User.id)).scalar() or 0
    active_users = db.query(func.count(User.id)).filter(User.is_active == True).scalar() or 0
    return {
        "success": True,
        "data": {
            "totalOrganizations": total_orgs,
            "activeOrganizations": active_orgs,
            "suspendedOrganizations": max(0, total_orgs - active_orgs),
            "totalUsers": total_users,
            "activeUsers": active_users,
            "totalBots": db.query(func.count(BusinessBot.id)).scalar() or 0,
            "totalConversations": db.query(func.count(Conversation.id)).scalar() or 0,
            "totalTickets": db.query(func.count(Ticket.id)).scalar() or 0,
            "totalCampaigns": db.query(func.count(Campaign.id)).scalar() or 0,
            "totalKnowledgeBaseDocs": db.query(func.count(KnowledgeBaseDoc.id)).scalar() or 0,
        },
    }


@router.get("/superadmin/users")
def superadmin_users(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(User).order_by(desc(User.created_at)).limit(200).all()
    return {"success": True, "data": [_row(u, exclude={"password", "password_hash"}) for u in rows]}


@router.get("/superadmin/controls")
def superadmin_controls(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    return {
        "success": True,
        "data": {
            "database": {"connected": check_db_health()},
            "redis": {"connected": is_redis_ready()},
            "qdrant": qdrant_status(),
            "settings": [_row(s) for s in db.query(SystemSetting).all()],
        },
    }


@router.put("/superadmin/controls")
def update_superadmin_controls(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    for k, v in payload.items():
        row = db.query(SystemSetting).filter(SystemSetting.key == k).first()
        if row:
            row.value = v
        else:
            db.add(SystemSetting(key=k, value=v))
    db.commit()
    return {"success": True, "data": {**payload, "updated": True}}


# ---------------- Contact & Lead Import/Export ----------------


def _parse_tabular_upload(filename: str, raw: bytes) -> list[dict[str, str]]:
    lower = (filename or "").lower()
    if lower.endswith((".xlsx", ".xlsm")):
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [str(h or "").strip().lower().replace(" ", "_") for h in rows[0]]
        out: list[dict[str, str]] = []
        for r in rows[1:]:
            if not any(r):
                continue
            out.append({headers[i]: str(r[i] or "").strip() for i in range(min(len(headers), len(r))) if headers[i]})
        return out
    text = raw.decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    return [
        {str(k or "").strip().lower().replace(" ", "_"): str(v or "").strip() for k, v in row.items() if k}
        for row in reader
    ]


@router.post("/contacts/import")
async def import_contacts(
    file: UploadFile = File(...),
    groupId: str | None = Form(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    rows = _parse_tabular_upload(file.filename or "contacts.csv", raw)
    imported, skipped, errors = 0, 0, []
    for idx, row in enumerate(rows, start=2):
        email = (row.get("email") or row.get("email_address") or "").strip().lower() or None
        phone = (row.get("phone") or row.get("phone_number") or row.get("mobile") or "").strip() or None
        if not email and not phone:
            skipped += 1
            errors.append({"row": idx, "reason": "Missing email and phone"})
            continue
        dup = None
        if email:
            dup = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.email == email).first()
        if not dup and phone:
            dup = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.phone == phone).first()
        if dup:
            skipped += 1
            continue
        c = Contact(
            organization_id=auth.organization_id,
            first_name=row.get("first_name") or row.get("name") or "",
            last_name=row.get("last_name") or "",
            email=email,
            phone=phone,
            email_valid=bool(email and "@" in email),
            phone_valid=bool(phone and len(re.sub(r"\D", "", phone)) >= 7),
            source="import",
            custom_fields={},
        )
        db.add(c)
        db.flush()
        if groupId:
            db.add(ContactGroupMember(contact_id=c.id, contact_group_id=groupId))
        imported += 1
    db.commit()
    return {"success": True, "data": {"imported": imported, "skipped": skipped, "errors": errors[:50]}}


@router.post("/contacts/bulk-delete")
def bulk_delete_contacts(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    ids = payload.get("ids") or []
    if not ids:
        raise HTTPException(status_code=400, detail="ids list is required")
    deleted = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "data": {"deleted": deleted}}


@router.post("/leads/import")
async def import_leads(
    file: UploadFile = File(...),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    rows = _parse_tabular_upload(file.filename or "leads.csv", raw)
    imported, skipped = 0, 0
    for row in rows:
        email = (row.get("email") or "").strip().lower() or None
        if email and db.query(Lead).filter(Lead.organization_id == auth.organization_id, Lead.email == email).first():
            skipped += 1
            continue
        lead = Lead(
            organization_id=auth.organization_id,
            first_name=row.get("first_name") or row.get("name") or "",
            last_name=row.get("last_name") or "",
            email=email,
            phone=(row.get("phone") or "").strip() or None,
            company_name=row.get("company") or row.get("company_name") or None,
            status="new",
            source="import",
            owner_id=auth.user_id,
            created_by=auth.user_id,
            custom_fields={},
        )
        db.add(lead)
        imported += 1
    db.commit()
    return {"success": True, "data": {"imported": imported, "skipped": skipped}}


@router.get("/leads/export")
def export_leads(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Lead).filter(Lead.organization_id == auth.organization_id).order_by(desc(Lead.created_at)).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "first_name", "last_name", "email", "phone", "company_name", "status", "source", "priority", "created_at"])
    for r in rows:
        writer.writerow([r.id, r.first_name or "", r.last_name or "", r.email or "", r.phone or "", r.company_name or "", r.status, r.source or "", r.priority or "", r.created_at.isoformat() if r.created_at else ""])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads_export.csv"},
    )


@router.post("/leads/bulk-delete")
def bulk_delete_leads(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    ids = payload.get("ids") or []
    if not ids:
        raise HTTPException(status_code=400, detail="ids list is required")
    deleted = db.query(Lead).filter(Lead.organization_id == auth.organization_id, Lead.id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "data": {"deleted": deleted}}


# ---------------- Knowledge Base Website Crawler (SSRF-safe) ----------------


def _validate_public_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only valid http/https URLs are allowed")
    host = parsed.hostname
    if host.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise HTTPException(status_code=400, detail="Internal/loopback hosts are not permitted")
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise HTTPException(status_code=400, detail="Target URL resolves to a restricted network address")
    except socket.gaierror as exc:
        raise HTTPException(status_code=400, detail=f"Unable to resolve host: {exc}")
    return raw_url.strip()


@router.post("/knowledge-base/crawl")
def crawl_kb_website(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    url = _validate_public_url(payload.get("url") or "")
    bot_id = payload.get("botId") or payload.get("bot_id")
    with httpx.Client(timeout=15.0, follow_redirects=False) as client:
        resp = client.get(url, headers={"User-Agent": "AminoidKB/1.0"})
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Failed to fetch URL (HTTP {resp.status_code})")
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = (soup.title.string.strip() if soup.title and soup.title.string else "") or url
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    if len(text) < 20:
        raise HTTPException(status_code=400, detail="Extracted page text is too short to index")

    if not bot_id:
        default_bot = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).first()
        if not default_bot:
            raise HTTPException(status_code=400, detail="botId is required")
        bot_id = default_bot.id

    doc = KnowledgeBaseDoc(
        organization_id=auth.organization_id,
        bot_id=bot_id,
        title=title[:255],
        type="website",
        source_url=url,
        content=text[:50000],
        is_indexed=False,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    count = index_kb_document(
        doc_id=doc.id,
        organization_id=auth.organization_id,
        bot_id=doc.bot_id,
        title=doc.title,
        content=text[:50000],
    )
    if count > 0:
        doc.is_indexed = True
        doc.vector_id = doc.id
        db.commit()
        db.refresh(doc)
    return {"success": True, "data": {**_row(doc), "sourceType": doc.type, "status": "indexed" if doc.is_indexed else "pending", "chunkCount": count or 1}}


# ---------------- Public CSAT & RAG Evaluation ----------------


@router.post("/tickets/{ticket_id}/csat-link")
def create_csat_link(ticket_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    csat_token = jwt.encode(
        {"ticketId": t.id, "purpose": "csat", "exp": datetime.now(timezone.utc) + timedelta(days=30)},
        settings.jwt_secret,
        algorithm="HS256",
    )
    return {"success": True, "data": {"token": csat_token, "url": f"{settings.FRONTEND_URL.rstrip('/')}/csat/{csat_token}"}}


def _decode_csat_token(token: str) -> str:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        if payload.get("purpose") != "csat" or not payload.get("ticketId"):
            raise ValueError("Invalid CSAT purpose")
        return str(payload["ticketId"])
    except Exception:
        raise HTTPException(status_code=400, detail="This survey link is invalid or has expired")


@router.get("/public/csat/{token}")
def get_public_csat(token: str, db: Session = Depends(get_db)):
    ticket_id = _decode_csat_token(token)
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="This survey is no longer available")
    return {"success": True, "data": {"subject": t.subject, "alreadySubmitted": t.csat_submitted_at is not None}}


@router.post("/public/csat/{token}")
def submit_public_csat(token: str, payload: dict[str, Any], db: Session = Depends(get_db)):
    ticket_id = _decode_csat_token(token)
    rating = payload.get("rating")
    if not isinstance(rating, int) or rating < 1 or rating > 5:
        raise HTTPException(status_code=400, detail="rating must be an integer from 1 to 5")
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="This survey is no longer available")
    t.csat_rating = rating
    t.csat_comment = payload.get("comment")
    t.csat_submitted_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "data": {"submitted": True}}


@router.post("/knowledge-base/feedback")
def submit_rag_feedback(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    question = (payload.get("question") or "").strip()
    answer = (payload.get("answer") or "").strip()
    rating = (payload.get("rating") or "positive").lower()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="question and answer are required")
    fb = RagFeedback(
        organization_id=auth.organization_id,
        bot_id=payload.get("botId") or payload.get("bot_id"),
        user_id=auth.user_id,
        question=question,
        answer=answer,
        rating=rating,
        corrected_answer=payload.get("correctedAnswer") or payload.get("corrected_answer"),
        status="reviewed" if payload.get("correctedAnswer") or payload.get("corrected_answer") else "pending",
    )
    db.add(fb)
    db.commit()
    db.refresh(fb)
    return {"success": True, "data": _row(fb)}


@router.get("/knowledge-base/eval")
def evaluate_rag(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org_id = auth.organization_id
    total_fb = db.query(func.count(RagFeedback.id)).filter(RagFeedback.organization_id == org_id).scalar() or 0
    pos_fb = db.query(func.count(RagFeedback.id)).filter(RagFeedback.organization_id == org_id, RagFeedback.rating == "positive").scalar() or 0
    avg_conf = db.query(func.avg(AiResponseLog.confidence_score)).filter(AiResponseLog.organization_id == org_id).scalar()
    avg_lat = db.query(func.avg(AiResponseLog.latency_ms)).filter(AiResponseLog.organization_id == org_id).scalar()
    return {
        "success": True,
        "data": {
            "totalFeedback": total_fb,
            "positiveRate": round((pos_fb / total_fb) * 100, 1) if total_fb else 0.0,
            "avgConfidence": round(float(avg_conf), 3) if avg_conf is not None else None,
            "avgLatencyMs": int(avg_lat) if avg_lat is not None else None,
        },
    }


# ---------------- Organization Business Hours ----------------


def is_within_business_hours(org: Organization, at: datetime | None = None) -> bool:
    if not org.business_hours_start or not org.business_hours_end:
        return True
    try:
        tz = ZoneInfo(org.timezone or "UTC")
        local_dt = (at or datetime.now(timezone.utc)).astimezone(tz)
        now_min = local_dt.hour * 60 + local_dt.minute
        sh, sm = map(int, org.business_hours_start.split(":"))
        eh, em = map(int, org.business_hours_end.split(":"))
        start_min, end_min = sh * 60 + sm, eh * 60 + em
        if start_min <= end_min:
            return start_min <= now_min < end_min
        return now_min >= start_min or now_min < end_min
    except Exception:
        return True


@router.get("/settings/business-hours")
def get_business_hours(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == auth.organization_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {
        "success": True,
        "data": {
            "timezone": org.timezone,
            "business_hours_start": org.business_hours_start,
            "business_hours_end": org.business_hours_end,
            "is_open_now": is_within_business_hours(org),
        },
    }



@router.put("/settings/business-hours")
def update_business_hours(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == auth.organization_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    if payload.get("timezone"):
        try:
            ZoneInfo(payload["timezone"])
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid IANA timezone")
        org.timezone = payload["timezone"]
    if payload.get("business_hours_start"):
        org.business_hours_start = str(payload["business_hours_start"])
    if payload.get("business_hours_end"):
        org.business_hours_end = str(payload["business_hours_end"])
    db.commit()
    return {
        "success": True,
        "data": {
            "timezone": org.timezone,
            "business_hours_start": org.business_hours_start,
            "business_hours_end": org.business_hours_end,
            "is_open_now": is_within_business_hours(org),
        },
    }


# ---------------- Additional AR / CRM / Admin HTTP Method Parity ----------------


def _encrypt_smtp_password(plain: str) -> str:
    import base64, hashlib, os
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = hashlib.sha256(settings.email_encryption_key.encode("utf-8")).digest()
    iv = os.urandom(12)
    ct_tag = AESGCM(key).encrypt(iv, plain.encode("utf-8"), None)
    ct, tag = ct_tag[:-16], ct_tag[-16:]
    return "v1:" + ":".join(base64.b64encode(x).decode("ascii") for x in (iv, tag, ct))


@router.post("/email-settings/smtp")
def create_smtp_account(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    pwd = payload.get("password") or ""
    if not pwd:
        raise HTTPException(status_code=400, detail="password is required")
    acc = SmtpAccount(
        organization_id=auth.organization_id,
        name=payload.get("name", "SMTP Account"),
        provider=payload.get("provider", "custom"),
        host=payload.get("host", ""),
        port=int(payload.get("port", 587)),
        secure=bool(payload.get("secure", False)),
        username=payload.get("username", ""),
        encrypted_password=_encrypt_smtp_password(pwd),
        from_name=payload.get("fromName") or payload.get("from_name"),
        from_email=payload.get("fromEmail") or payload.get("from_email") or "",
        reply_to_email=payload.get("replyToEmail") or payload.get("reply_to_email"),
        bounce_email=payload.get("bounceEmail") or payload.get("bounce_email"),
        dkim_selector=payload.get("dkimSelector") or payload.get("dkim_selector"),
        is_default=bool(payload.get("isDefault", payload.get("is_default", False))),
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return {"success": True, "data": _row(acc, exclude={"encrypted_password"})}


@router.patch("/email-settings/smtp/{smtp_id}")
@router.put("/email-settings/smtp/{smtp_id}")
def update_smtp_account(smtp_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    acc = db.query(SmtpAccount).filter(SmtpAccount.id == smtp_id, SmtpAccount.organization_id == auth.organization_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="SMTP account not found")
    for k, attr in [("name", "name"), ("provider", "provider"), ("host", "host"), ("port", "port"), ("secure", "secure"), ("username", "username"), ("fromName", "from_name"), ("fromEmail", "from_email"), ("replyToEmail", "reply_to_email"), ("bounceEmail", "bounce_email"), ("dkimSelector", "dkim_selector"), ("isDefault", "is_default")]:
        if k in payload:
            setattr(acc, attr, payload[k])
    if payload.get("password"):
        acc.encrypted_password = _encrypt_smtp_password(payload["password"])
    db.commit()
    db.refresh(acc)
    return {"success": True, "data": _row(acc, exclude={"encrypted_password"})}


@router.get("/conversations/{conv_id}")
def get_conversation_detail(conv_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Conversation not found")
    cust = db.query(Customer).filter(Customer.id == c.customer_id).first() if c.customer_id else None
    ag = db.query(User).filter(User.id == c.assigned_agent_id).first() if c.assigned_agent_id else None
    msgs = db.query(Message).filter(Message.conversation_id == c.id).order_by(Message.created_at.asc()).all()
    ticket = db.query(Ticket).filter(Ticket.conversation_id == c.id).order_by(desc(Ticket.created_at)).first()
    display_name = ((cust.name or cust.email or cust.phone or cust.channel_user_id) if cust else None) or "Unknown customer"
    return {
        "success": True,
        "data": {
            "conversation": {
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
                "tags": c.tags if isinstance(c.tags, list) else [],
                "subject": c.subject,
                "lastMessageAt": c.last_message_at.isoformat() if c.last_message_at else None,
            },
            "messages": [
                {
                    "id": m.id,
                    "conversationId": m.conversation_id,
                    "sender": m.sender,
                    "senderUserId": m.sender_user_id,
                    "content": m.content,
                    "status": m.status,
                    "externalId": m.external_id,
                    "confidenceScore": m.confidence_score,
                    "attachments": m.attachments if isinstance(m.attachments, list) else [],
                    "createdAt": m.created_at.isoformat() if m.created_at else None,
                }
                for m in msgs
            ],
            "ticket": {
                "id": ticket.id,
                "status": ticket.status,
                "priority": ticket.priority,
                "slaDueAt": ticket.sla_due_at.isoformat() if ticket.sla_due_at else None,
                "slaBreached": bool(ticket.sla_breached),
            } if ticket else None,
        },
    }


@router.get("/conversations/{conv_id}/notes")
def list_conversation_notes(conv_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Conversation not found")
    logs = (
        db.query(AuditLog)
        .filter(
            AuditLog.organization_id == auth.organization_id,
            AuditLog.entity_type == "conversation",
            AuditLog.entity_id == conv_id,
            AuditLog.action == "note_added",
        )
        .order_by(desc(AuditLog.created_at))
        .all()
    )
    user_ids = list({l.user_id for l in logs if l.user_id})
    users = {u.id: u.name for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}
    return {
        "success": True,
        "data": [
            {
                "id": l.id,
                "content": (l.metadata_ or {}).get("content", "") if isinstance(l.metadata_, dict) else "",
                "author": {"id": l.user_id, "name": users.get(l.user_id, "Agent")},
                "createdAt": l.created_at.isoformat() if l.created_at else None,
            }
            for l in logs
        ],
    }


@router.post("/conversations/{conv_id}/notes")
def create_conversation_note(conv_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    c = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Conversation not found")
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    entry = AuditLog(
        organization_id=auth.organization_id,
        user_id=auth.user_id,
        action="note_added",
        entity_type="conversation",
        entity_id=conv_id,
        metadata_={"content": content},
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    u = db.query(User).filter(User.id == auth.user_id).first()
    return {
        "success": True,
        "data": {
            "id": entry.id,
            "content": content,
            "author": {"id": auth.user_id, "name": u.name if u else "Agent"},
            "createdAt": entry.created_at.isoformat() if entry.created_at else None,
        },
    }


@router.get("/tickets/{ticket_id}")
def get_ticket_detail(ticket_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return {"success": True, "data": _row(t)}


@router.get("/tickets/{ticket_id}/csat-link")
def get_csat_link(ticket_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    return create_csat_link(ticket_id, auth, db)


@router.post("/tickets/{ticket_id}/merge")
def merge_ticket(ticket_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Ticket not found")
    t.merged_into_ticket_id = payload.get("targetTicketId")
    t.status = "closed"
    db.commit()
    return {"success": True, "data": _row(t)}


@router.get("/leads/{lead_id}")
def get_lead_detail(lead_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"success": True, "data": _row(lead)}


@router.patch("/leads/{lead_id}/status")
def update_lead_status(lead_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    lead.status = payload.get("status", lead.status)
    db.commit()
    return {"success": True, "data": _row(lead)}


@router.get("/companies/{company_id}")
def get_company_detail(company_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    comp = db.query(Company).filter(Company.id == company_id, Company.organization_id == auth.organization_id).first()
    if not comp:
        raise HTTPException(status_code=404, detail="Company not found")
    return {"success": True, "data": _row(comp)}


@router.patch("/companies/{company_id}")
@router.put("/companies/{company_id}")
def update_company(company_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    comp = db.query(Company).filter(Company.id == company_id, Company.organization_id == auth.organization_id).first()
    if not comp:
        raise HTTPException(status_code=404, detail="Company not found")
    for f in ["name", "website", "industry", "phone", "email", "address", "city", "country", "size", "description"]:
        if f in payload:
            setattr(comp, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(comp)}


@router.get("/opportunities/{opp_id}")
def get_opportunity_detail(opp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    opp = db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first()
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return {"success": True, "data": _row(opp)}


@router.patch("/opportunities/{opp_id}")
@router.put("/opportunities/{opp_id}")
def update_opportunity(opp_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    opp = db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first()
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    for f in ["name", "stage", "expected_revenue", "probability", "description", "lost_reason"]:
        if f in payload:
            setattr(opp, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(opp)}


@router.patch("/opportunities/{opp_id}/stage")
def update_opportunity_stage(opp_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    opp = db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first()
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    opp.stage = payload.get("stage", opp.stage)
    db.commit()
    return {"success": True, "data": _row(opp)}


@router.delete("/opportunities/{opp_id}")
def delete_opportunity(opp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    opp = db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first()
    if not opp:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    db.delete(opp)
    db.commit()
    return {"success": True}


def _appointment_dto(ap: Appointment, db: Session) -> dict[str, Any]:
    cust = db.query(Customer).filter(Customer.id == ap.customer_id).first() if ap.customer_id else None
    return {
        "id": ap.id,
        "organizationId": ap.organization_id,
        "customerId": ap.customer_id,
        "customer": {"id": cust.id, "name": cust.name, "email": cust.email, "phone": cust.phone} if cust else None,
        "title": ap.title,
        "description": ap.description,
        "startTime": ap.start_time.replace(tzinfo=timezone.utc).isoformat() if ap.start_time else None,
        "endTime": ap.end_time.replace(tzinfo=timezone.utc).isoformat() if ap.end_time else None,
        "status": ap.status,
        "provider": ap.provider,
        "createdAt": ap.created_at.isoformat() if ap.created_at else None,
    }


@router.post("/appointments")
def create_appointment(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    st = datetime.fromisoformat(str(payload.get("start_time") or payload.get("startTime") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00"))
    et = datetime.fromisoformat(str(payload.get("end_time") or payload.get("endTime") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00"))
    ap = Appointment(
        organization_id=auth.organization_id,
        customer_id=payload.get("customer_id") or payload.get("customerId"),
        title=payload.get("title", "Appointment"),
        start_time=st,
        end_time=et,
        description=payload.get("description"),
        status=payload.get("status", "scheduled"),
    )
    db.add(ap)
    db.commit()
    db.refresh(ap)
    return {"success": True, "data": _appointment_dto(ap, db)}


@router.patch("/appointments/{appt_id}")
@router.patch("/appointments/{appt_id}/status")
def update_appointment(appt_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    ap = db.query(Appointment).filter(Appointment.id == appt_id, Appointment.organization_id == auth.organization_id).first()
    if not ap:
        raise HTTPException(status_code=404, detail="Appointment not found")
    for f in ["title", "description", "status"]:
        if f in payload:
            setattr(ap, f, payload[f])
    if "customerId" in payload or "customer_id" in payload:
        ap.customer_id = payload.get("customerId") or payload.get("customer_id")
    if payload.get("startTime") or payload.get("start_time"):
        ap.start_time = datetime.fromisoformat(str(payload.get("startTime") or payload.get("start_time")).replace("Z", "+00:00"))
    if payload.get("endTime") or payload.get("end_time"):
        ap.end_time = datetime.fromisoformat(str(payload.get("endTime") or payload.get("end_time")).replace("Z", "+00:00"))
    db.commit()
    db.refresh(ap)
    return {"success": True, "data": _appointment_dto(ap, db)}


@router.delete("/appointments/{appt_id}")
def delete_appointment(appt_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    ap = db.query(Appointment).filter(Appointment.id == appt_id, Appointment.organization_id == auth.organization_id).first()
    if not ap:
        raise HTTPException(status_code=404, detail="Appointment not found")
    db.delete(ap)
    db.commit()
    return {"success": True}


@router.get("/campaigns/eligibility")
def check_campaign_eligibility(
    channel: str = Query("telegram"),
    groupId: str | None = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    if groupId:
        member_ids = [m.contact_id for m in db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == groupId).all()]
        contacts = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.id.in_(member_ids)).all() if member_ids else []
    else:
        contacts = db.query(Contact).filter(Contact.organization_id == auth.organization_id).all()

    ch = channel.lower()
    eligible, missing_chat_id, blocked, missing_contact = 0, 0, 0, 0
    for c in contacts:
        cf = c.custom_fields if isinstance(c.custom_fields, dict) else {}
        if ch == "telegram":
            if cf.get("telegramBlocked"):
                blocked += 1
            elif not cf.get("telegramChatId"):
                missing_chat_id += 1
            else:
                eligible += 1
        elif ch == "email":
            if c.email:
                eligible += 1
            else:
                missing_contact += 1
        elif ch == "whatsapp":
            if c.phone:
                eligible += 1
            else:
                missing_contact += 1

    return {
        "success": True,
        "data": {
            "channel": ch,
            "total": len(contacts),
            "eligible": eligible,
            "missingChatId": missing_chat_id,
            "blocked": blocked,
            "missingContact": missing_contact,
            "ineligible": len(contacts) - eligible,
        },
    }


@router.post("/campaigns")
def create_ar_campaign(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot_id = payload.get("bot_id") or payload.get("botId")
    if not bot_id:
        b = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).first()
        bot_id = b.id if b else ""
    sched_raw = payload.get("scheduledAt") or payload.get("scheduled_at")
    sched_dt = datetime.fromisoformat(str(sched_raw).replace("Z", "+00:00")) if sched_raw else None
    send_now = bool(payload.get("sendNow") or payload.get("send_now"))
    exclude_ineligible = bool(payload.get("excludeIneligible"))
    channel = (payload.get("channel") or "email").lower()
    status = "scheduled" if sched_dt and not send_now else (payload.get("status") or "draft")
    camp = Campaign(
        organization_id=auth.organization_id,
        bot_id=bot_id,
        contact_group_id=payload.get("contact_group_id") or payload.get("contactGroupId"),
        name=payload.get("name", "Campaign"),
        channel=channel,
        message_template=payload.get("message_template") or payload.get("messageTemplate") or "",
        email_subject=payload.get("email_subject") or payload.get("emailSubject"),
        scheduled_at=sched_dt,
        status=status,
        created_by=auth.user_id,
    )
    db.add(camp)
    db.flush()
    contact_ids = payload.get("contactIds") if isinstance(payload.get("contactIds"), list) else None
    if contact_ids:
        contacts = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.id.in_(contact_ids)).all()
    elif camp.contact_group_id:
        member_ids = [
            m.contact_id
            for m in db.query(ContactGroupMember).filter(ContactGroupMember.contact_group_id == camp.contact_group_id).all()
        ]
        contacts = db.query(Contact).filter(Contact.organization_id == auth.organization_id, Contact.id.in_(member_ids)).all() if member_ids else []
    else:
        contacts = []

    if exclude_ineligible:
        filtered = []
        for ct in contacts:
            cf = ct.custom_fields if isinstance(ct.custom_fields, dict) else {}
            if channel == "telegram":
                if cf.get("telegramChatId") and not cf.get("telegramBlocked"):
                    filtered.append(ct)
            elif channel == "email" and ct.email:
                filtered.append(ct)
            elif channel == "whatsapp" and ct.phone:
                filtered.append(ct)
        contacts = filtered
        if not contacts:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"No eligible {channel} recipients found in the selection.")

    for ct in contacts:
        db.add(CampaignRecipient(campaign_id=camp.id, contact_id=ct.id, status="pending"))
    camp.total_recipients = len(contacts)
    db.commit()
    db.refresh(camp)
    if send_now:
        execute_campaign_send(db, camp, retry_only=False)
    return {"success": True, "data": _campaign_dto(db, camp)}


@router.get("/campaigns/{camp_id}")
def get_ar_campaign(camp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == camp_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return {"success": True, "data": _campaign_dto(db, camp)}


@router.delete("/campaigns/{camp_id}")
def delete_ar_campaign(camp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == camp_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    db.delete(camp)
    db.commit()
    return {"success": True}


@router.post("/campaigns/{camp_id}/pause")
def pause_ar_campaign(camp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == camp_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    camp.status = "paused"
    db.commit()
    return {"success": True, "data": _row(camp)}


@router.post("/campaigns/{camp_id}/resume")
def resume_ar_campaign(camp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter(Campaign.id == camp_id, Campaign.organization_id == auth.organization_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    camp.status = "running"
    db.commit()
    return {"success": True, "data": _row(camp)}


@router.patch("/departments/{dept_id}")
def update_department(dept_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    d = db.query(Department).filter(Department.id == dept_id, Department.organization_id == auth.organization_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Department not found")
    for f in ["name", "description"]:
        if f in payload:
            setattr(d, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(d)}


@router.patch("/teams/{team_id}")
def update_team(team_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    t = db.query(Team).filter(Team.id == team_id, Team.organization_id == auth.organization_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    for f in ["name", "department_id", "leader_id"]:
        if f in payload:
            setattr(t, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(t)}


@router.patch("/roles/{role_id}")
def update_role(role_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    r = db.query(Role).filter(Role.id == role_id, Role.organization_id == auth.organization_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Role not found")
    for f in ["name", "description", "permissions"]:
        if f in payload:
            setattr(r, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(r)}


@router.patch("/workflows/{wf_id}")
def update_workflow(wf_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    w = db.query(Workflow).filter(Workflow.id == wf_id, Workflow.organization_id == auth.organization_id).first()
    if not w:
        raise HTTPException(status_code=404, detail="Workflow not found")
    for f in ["name", "trigger_type", "conditions", "actions", "is_active"]:
        if f in payload:
            setattr(w, f, payload[f])
    db.commit()
    return {"success": True, "data": _row(w)}


@router.patch("/notifications/{notif_id}/read")
def patch_notification_read(notif_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    n = db.query(Notification).filter(Notification.id == notif_id, Notification.organization_id == auth.organization_id).first()
    if n:
        n.is_read = True
        db.commit()
    return {"success": True}


@router.patch("/notifications/read-all")
def patch_notifications_read_all(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    db.query(Notification).filter(Notification.organization_id == auth.organization_id, Notification.user_id == auth.user_id).update({"is_read": True})
    db.commit()
    return {"success": True}


@router.delete("/channels/telegram/{bot_id}")
def disconnect_telegram(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    if bot.telegram_bot_token:
        try:
            delete_webhook(decrypt_token(bot.telegram_bot_token))
        except Exception:
            pass
    bot.telegram_bot_token = None
    bot.telegram_enabled = False
    bot.telegram_webhook_configured = False
    db.commit()
    return {"success": True, "data": {"id": bot.id, "disconnected": True}}


@router.post("/channels/whatsapp/{bot_id}/test")
def test_whatsapp_channel(
    bot_id: str,
    payload: dict[str, Any] | None = None,
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    phone_id = bot.whatsapp_phone_number_id or settings.WHATSAPP_PHONE_NUMBER_ID
    token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else settings.WHATSAPP_ACCESS_TOKEN
    if not phone_id or not token:
        raise HTTPException(status_code=400, detail="WhatsApp Phone Number ID and access token must be configured first")

    check = validate_wa_phone(phone_id, token)
    if not check.get("ok"):
        raise HTTPException(status_code=400, detail=check.get("error") or "WhatsApp credential verification failed")

    to_num = str((payload or {}).get("to") or "").strip()
    test_result = None
    if to_num:
        template_name = (payload or {}).get("templateName") or "hello_world"
        lang = (payload or {}).get("languageCode") or "en_US"
        if (payload or {}).get("text"):
            test_result = send_text_message(phone_id, token, to_num, str(payload["text"]))
        else:
            test_result = send_wa_template(phone_id, token, to_num, template_name, lang)

    return {"success": True, "data": {"verified": True, "phone": check.get("data"), "testMessage": test_result}}


@router.get("/channels/whatsapp/{bot_id}/templates")
def list_whatsapp_templates(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else settings.WHATSAPP_ACCESS_TOKEN
    waba_id = settings.WHATSAPP_BUSINESS_ACCOUNT_ID
    if not token or not waba_id:
        raise HTTPException(status_code=400, detail="WhatsApp access token and WHATSAPP_BUSINESS_ACCOUNT_ID are required")
    res = fetch_wa_templates(waba_id, token)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Failed to fetch WhatsApp templates")
    return {"success": True, "data": res.get("templates") or []}


@router.post("/channels/whatsapp/{bot_id}/send")
def send_single_whatsapp(bot_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    phone_id = bot.whatsapp_phone_number_id or settings.WHATSAPP_PHONE_NUMBER_ID
    token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else settings.WHATSAPP_ACCESS_TOKEN
    if not phone_id or not token:
        raise HTTPException(status_code=400, detail="WhatsApp credentials not configured")
    to_num = str(payload.get("to") or "").strip()
    if not to_num:
        raise HTTPException(status_code=400, detail="Recipient phone number 'to' is required")
    msg_type = (payload.get("type") or "text").lower()
    if msg_type == "template":
        res = send_wa_template(phone_id, token, to_num, payload.get("templateName") or "hello_world", payload.get("languageCode") or "en_US", payload.get("components"))
    elif msg_type in ("image", "video", "document"):
        res = send_wa_media(phone_id, token, to_num, msg_type, payload.get("mediaUrl") or "", payload.get("caption"), payload.get("filename"))
    else:
        res = send_text_message(phone_id, token, to_num, payload.get("text") or "")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "WhatsApp send failed")
    return {"success": True, "data": res}


@router.delete("/channels/whatsapp/{bot_id}")
def disconnect_whatsapp(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot.whatsapp_access_token = None
    bot.whatsapp_phone_number_id = None
    bot.whatsapp_enabled = False
    db.commit()
    return {"success": True, "data": {"id": bot.id, "disconnected": True}}


@router.get("/billing")
def get_billing_summary(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    sub = db.query(Subscription).filter(Subscription.organization_id == auth.organization_id).first()
    invs = db.query(Invoice).filter(Invoice.organization_id == auth.organization_id).order_by(desc(Invoice.created_at)).all()
    plans = db.query(Plan).filter(Plan.is_active == True).all()
    return {"success": True, "data": {"subscription": _row(sub) if sub else None, "invoices": [_row(i) for i in invs], "plans": [_row(p) for p in plans]}}


@router.get("/audit-logs/export")
def export_audit_logs(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(AuditLog).filter(AuditLog.organization_id == auth.organization_id).order_by(desc(AuditLog.created_at)).limit(500).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "action", "entity_type", "entity_id", "user_id", "ip_address", "created_at"])
    for r in rows:
        w.writerow([r.id, r.action, r.entity_type or "", r.entity_id or "", r.user_id or "", r.ip_address or "", r.created_at.isoformat() if r.created_at else ""])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=audit_logs.csv"})


@router.get("/admin/organizations/{org_id}")
def admin_get_org(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {"success": True, "data": _org_dto(org, db)}


@router.post("/admin/organizations/{org_id}/activate")
def admin_activate_org(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    org.is_active = True
    db.commit()
    return {"success": True, "data": _org_dto(org, db)}


@router.post("/admin/organizations/{org_id}/suspend")
def admin_suspend_org(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    org.is_active = False
    db.commit()
    return {"success": True, "data": _org_dto(org, db)}


@router.post("/admin/organizations/{org_id}/reset-password")
def admin_reset_org_password(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    owner = (
        db.query(User).filter(User.organization_id == org_id, User.email == org.owner_email).first()
        or db.query(User).filter(User.organization_id == org_id).first()
    )
    if not owner:
        raise HTTPException(status_code=404, detail="No user found in organization")
    temp_password = secrets.token_urlsafe(10)
    owner.password = hash_password(temp_password)
    db.commit()
    return {"success": True, "data": {"email": owner.email, "temporaryPassword": temp_password}}


@router.post("/admin/organizations/{org_id}/impersonate")
def admin_impersonate_org(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    owner = (
        db.query(User).filter(User.organization_id == org_id, User.is_active == True, User.role == "org_admin").first()
        or db.query(User).filter(User.organization_id == org_id, User.is_active == True).first()
    )
    if not owner:
        raise HTTPException(status_code=404, detail="No active user found to impersonate")
    token = create_access_token(
        {"userId": owner.id, "email": owner.email, "role": owner.role, "organizationId": owner.organization_id, "impersonated": True},
        expires_minutes=60,
    )
    return {
        "success": True,
        "data": {
            "accessToken": token,
            "user": {"id": owner.id, "name": owner.name, "email": owner.email, "role": owner.role, "organizationId": owner.organization_id},
            "organization": _org_dto(org, db),
        },
    }


@router.get("/admin/organizations/{org_id}/users")
def admin_org_users(org_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(User).filter(User.organization_id == org_id).all()
    return {"success": True, "data": [_row(u, exclude={"password", "password_hash"}) for u in rows]}


@router.get("/admin/invoices")
def admin_invoices(
    organizationId: str | None = Query(None),
    _auth: AuthContext = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    q = db.query(Invoice)
    if organizationId:
        q = q.filter(Invoice.organization_id == organizationId)
    rows = q.order_by(desc(Invoice.created_at)).limit(100).all()
    org_map = {o.id: o.name for o in db.query(Organization).all()}
    out = []
    for i in rows:
        out.append({
            "id": i.id,
            "organizationId": i.organization_id,
            "organizationName": org_map.get(i.organization_id),
            "subscriptionId": i.subscription_id,
            "invoiceNumber": i.invoice_number,
            "amountUsd": float(i.amount_usd or 0),
            "status": i.status,
            "issuedAt": i.issued_at.isoformat() if i.issued_at else None,
            "dueAt": i.due_at.isoformat() if i.due_at else None,
            "paidAt": i.paid_at.isoformat() if i.paid_at else None,
            "createdAt": i.created_at.isoformat() if i.created_at else None,
        })
    return {"success": True, "data": out}


@router.post("/admin/invoices", status_code=201)
def admin_create_invoice(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    org_id = payload.get("organizationId") or payload.get("organization_id")
    amount = payload.get("amountUsd") if payload.get("amountUsd") is not None else payload.get("amount_usd")
    due_raw = payload.get("dueAt") or payload.get("due_at")
    if not org_id or amount is None:
        raise HTTPException(status_code=400, detail="organizationId and amountUsd are required")
    due_dt = datetime.fromisoformat(str(due_raw).replace("Z", "+00:00")) if due_raw else datetime.now(timezone.utc) + timedelta(days=14)
    inv = Invoice(
        organization_id=org_id,
        invoice_number=f"INV-{int(datetime.now(timezone.utc).timestamp())}",
        amount_usd=float(amount),
        status="pending",
        issued_at=datetime.now(timezone.utc),
        due_at=due_dt,
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return {"success": True, "data": _row(inv)}


@router.post("/admin/invoices/{invoice_id}/mark-paid")
def admin_mark_invoice_paid(invoice_id: str, _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    inv.status = "paid"
    inv.paid_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "data": _row(inv)}


@router.get("/admin/payments")
def admin_payments(organizationId: str | None = Query(None), _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    q = db.query(Invoice).filter(Invoice.status == "paid")
    if organizationId:
        q = q.filter(Invoice.organization_id == organizationId)
    rows = q.order_by(desc(Invoice.paid_at)).limit(100).all()
    return {
        "success": True,
        "data": [
            {
                "id": i.id,
                "organizationId": i.organization_id,
                "invoiceId": i.id,
                "invoiceNumber": i.invoice_number,
                "amountUsd": float(i.amount_usd or 0),
                "status": "succeeded",
                "paidAt": i.paid_at.isoformat() if i.paid_at else None,
            }
            for i in rows
        ],
    }


@router.get("/admin/subscriptions")
def admin_subscriptions(organizationId: str | None = Query(None), _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    q = db.query(Subscription)
    if organizationId:
        q = q.filter(Subscription.organization_id == organizationId)
    rows = q.limit(100).all()
    org_map = {o.id: o.name for o in db.query(Organization).all()}
    return {
        "success": True,
        "data": [
            {
                **_row(s),
                "organizationId": s.organization_id,
                "organizationName": org_map.get(s.organization_id),
                "planKey": s.plan_key,
            }
            for s in rows
        ],
    }


@router.get("/admin/settings")
def admin_get_settings(_auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    rows = db.query(SystemSetting).all()
    out = []
    for s in rows:
        d = _row(s)
        if any(tok in (s.key or "").lower() for tok in ("secret", "password", "token", "api_key")):
            d["value"] = "••••••••" if s.value else ""
        out.append(d)
    return {"success": True, "data": out}


@router.put("/admin/settings")
def admin_upsert_setting(payload: dict[str, Any], _auth: AuthContext = Depends(require_roles("super_admin")), db: Session = Depends(get_db)):
    key = (payload.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row:
        row.value = payload.get("value")
    else:
        row = SystemSetting(key=key, value=payload.get("value"))
        db.add(row)
    db.commit()
    db.refresh(row)
    return {"success": True, "data": _row(row)}


# ---------------- Customers & CRM Timelines / Notes ----------------


@router.get("/customers/{customer_id}/timeline")
def get_customer_timeline(customer_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    cust = db.query(Customer).filter(Customer.id == customer_id, Customer.organization_id == auth.organization_id).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    convs = (
        db.query(Conversation)
        .filter(Conversation.organization_id == auth.organization_id, Conversation.customer_id == customer_id)
        .order_by(desc(Conversation.created_at))
        .limit(50)
        .all()
    )
    tickets = (
        db.query(Ticket)
        .filter(Ticket.organization_id == auth.organization_id, Ticket.customer_id == customer_id)
        .order_by(desc(Ticket.created_at))
        .limit(50)
        .all()
    )
    events = [
        {"id": c.id, "type": "conversation", "channel": c.channel, "status": c.status, "createdAt": c.created_at.isoformat() if c.created_at else None}
        for c in convs
    ] + [
        {"id": t.id, "type": "ticket", "subject": t.subject, "status": t.status, "priority": t.priority, "createdAt": t.created_at.isoformat() if t.created_at else None}
        for t in tickets
    ]
    events.sort(key=lambda x: x.get("createdAt") or "", reverse=True)
    return {"success": True, "data": events}


@router.patch("/customers/{customer_id}")
def update_customer_profile(customer_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    cust = db.query(Customer).filter(Customer.id == customer_id, Customer.organization_id == auth.organization_id).first()
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    for field in ("name", "email", "phone"):
        if field in payload:
            setattr(cust, field, payload[field])
    if "metadata" in payload and isinstance(payload["metadata"], dict):
        cust.metadata_json = {**(cust.metadata_json or {}), **payload["metadata"]}
    db.commit()
    db.refresh(cust)
    return {"success": True, "data": {"id": cust.id, "name": cust.name, "email": cust.email, "phone": cust.phone, "channel": cust.channel, "metadata": cust.metadata_json}}


def _crm_timeline(db: Session, org_id: str, entity_type: str, entity_id: str):
    logs = (
        db.query(AuditLog)
        .filter(AuditLog.organization_id == org_id, AuditLog.entity_type == entity_type, AuditLog.entity_id == entity_id)
        .order_by(desc(AuditLog.created_at))
        .limit(100)
        .all()
    )
    return [
        {
            "id": l.id,
            "action": l.action,
            "content": (l.metadata_ or {}).get("content") if isinstance(l.metadata_, dict) else None,
            "metadata": l.metadata_ or {},
            "userId": l.user_id,
            "createdAt": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]


def _add_crm_note(db: Session, auth: AuthContext, entity_type: str, entity_id: str, content: str):
    text = (content or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="content is required")
    entry = AuditLog(
        organization_id=auth.organization_id,
        user_id=auth.user_id,
        action="note_added",
        entity_type=entity_type,
        entity_id=entity_id,
        metadata_={"content": text},
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return {"id": entry.id, "action": entry.action, "content": text, "userId": entry.user_id, "createdAt": entry.created_at.isoformat() if entry.created_at else None}


@router.get("/leads/{lead_id}/timeline")
def get_lead_timeline(lead_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"success": True, "data": _crm_timeline(db, auth.organization_id, "lead", lead_id)}


@router.post("/leads/{lead_id}/notes")
def add_lead_note(lead_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Lead).filter(Lead.id == lead_id, Lead.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"success": True, "data": _add_crm_note(db, auth, "lead", lead_id, payload.get("content") or "")}


@router.get("/companies/{company_id}/timeline")
def get_company_timeline(company_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Company).filter(Company.id == company_id, Company.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Company not found")
    return {"success": True, "data": _crm_timeline(db, auth.organization_id, "company", company_id)}


@router.post("/companies/{company_id}/notes")
def add_company_note(company_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Company).filter(Company.id == company_id, Company.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Company not found")
    return {"success": True, "data": _add_crm_note(db, auth, "company", company_id, payload.get("content") or "")}


@router.get("/opportunities/{opp_id}/timeline")
def get_opportunity_timeline(opp_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return {"success": True, "data": _crm_timeline(db, auth.organization_id, "opportunity", opp_id)}


@router.post("/opportunities/{opp_id}/notes")
def add_opportunity_note(opp_id: str, payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    if not db.query(Opportunity).filter(Opportunity.id == opp_id, Opportunity.organization_id == auth.organization_id).first():
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return {"success": True, "data": _add_crm_note(db, auth, "opportunity", opp_id, payload.get("content") or "")}
