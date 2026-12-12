import imaplib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.deps import AuthContext, get_current_auth
from app.core.security import decrypt_smtp_password, decrypt_token, encrypt_token
from app.database.session import get_db
from app.integrations.gemini_rag import (
    delete_kb_vectors,
    embed_text,
    generate_gemini_reply,
    get_qdrant_client,
    index_kb_document,
    retrieve_kb_chunks,
    stream_gemini_reply,
)
from app.models.core_ar import (
    AiResponseLog,
    BusinessBot,
    Conversation,
    KnowledgeBaseDoc,
    Message,
    SmtpAccount,
    Ticket,
    Workflow,
)
from app.modules.auto_resolution.services.email_service import derive_imap_host, send_with_smtp_account
from app.modules.auto_resolution.services.telegram_service import get_me, get_webhook_info, set_webhook
from app.modules.auto_resolution.services.whatsapp_service import validate_phone_number

router = APIRouter(tags=["Auto Resolution Extended"])


# ---------------- Bots CRUD ----------------


@router.post("/bots")
def create_bot(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = BusinessBot(
        organization_id=auth.organization_id,
        name=payload.get("name", "AI Support Bot"),
        system_prompt=payload.get("system_prompt") or payload.get("systemPrompt") or "You are a helpful AI customer support assistant.",
        ai_model=payload.get("ai_model") or payload.get("aiModel") or settings.GEMINI_MODEL,
        ai_temperature=float(payload.get("ai_temperature", payload.get("temperature", 0.4))),
        confidence_threshold=float(payload.get("confidence_threshold", payload.get("confidenceThreshold", 0.7))),
        is_active=bool(payload.get("is_active", True)),
    )
    db.add(bot)
    db.commit()
    db.refresh(bot)
    return {"success": True, "data": {"id": bot.id, "name": bot.name, "aiModel": bot.ai_model, "isActive": bot.is_active}}


def _mask_secret(raw: Optional[str]) -> str:
    if not raw:
        return ""
    return "••••••••••••••••"


def _is_masked(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip()
    return s.startswith("••") or s.startswith("***")


def _resolve_whatsapp_status(bot: BusinessBot) -> tuple[str, Optional[str], Optional[str]]:
    if not bot.whatsapp_enabled:
        return "Disabled", None, None
    wa_token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else ""
    if not bot.whatsapp_phone_number_id or not wa_token:
        return "Not Configured", None, None
    res = validate_phone_number(bot.whatsapp_phone_number_id, wa_token)
    if res.get("ok"):
        data = res.get("data") or {}
        return "Connected", data.get("display_phone_number"), data.get("verified_name")
    if res.get("errorCode") == 190:
        err_low = (res.get("error") or "").lower()
        return ("Expired Access Token" if "expired" in err_low else "Invalid Access Token"), None, None
    if res.get("errorCode") in (10, 200):
        return "Missing Permissions", None, None
    return "Connection Failed", None, None


@router.get("/bots/{bot_id}")
def get_bot(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")

    tg_token = decrypt_token(bot.telegram_bot_token) if bot.telegram_bot_token else ""
    tg_status = "Disabled"
    tg_username = None
    if bot.telegram_enabled:
        if not tg_token:
            tg_status = "Not Configured"
        else:
            me = get_me(tg_token)
            if me.get("ok"):
                tg_status = "Connected"
                uname = (me.get("result") or {}).get("username")
                tg_username = f"@{uname}" if uname else None
            elif "error" in me or "description" in me:
                tg_status = "Connection Failed"
            else:
                tg_status = "Unable to Verify"

    wa_status, wa_phone_display, wa_verified_name = _resolve_whatsapp_status(bot)

    return {
        "success": True,
        "data": {
            "id": bot.id,
            "name": bot.name,
            "systemPrompt": bot.system_prompt,
            "aiModel": bot.ai_model,
            "aiTemperature": bot.ai_temperature,
            "temperature": bot.ai_temperature,
            "confidenceThreshold": bot.confidence_threshold,
            "isActive": bot.is_active,
            "telegramEnabled": bot.telegram_enabled,
            "telegramBotToken": _mask_secret(bot.telegram_bot_token),
            "telegramTokenConfigured": bool(bot.telegram_bot_token),
            "telegramBotUsername": tg_username,
            "telegramConnectionStatus": tg_status,
            "telegramWebhookConfigured": bot.telegram_webhook_configured,
            "whatsappEnabled": bot.whatsapp_enabled,
            "whatsappPhoneNumberId": bot.whatsapp_phone_number_id,
            "whatsappAccessToken": _mask_secret(bot.whatsapp_access_token),
            "whatsappTokenConfigured": bool(bot.whatsapp_access_token),
            "whatsappConnectionStatus": wa_status,
            "whatsappPhoneDisplay": wa_phone_display,
            "whatsappVerifiedName": wa_verified_name,
            "whatsappWebhookVerifyToken": bot.whatsapp_webhook_verify_token,
            "emailEnabled": bot.email_enabled,
            "emailAddress": bot.email_address,
            "gmailEmailAddress": bot.gmail_email_address,
            "smtpHost": bot.smtp_host,
            "smtpPort": bot.smtp_port,
            "smtpUser": bot.smtp_user,
            "smtpPassword": _mask_secret(bot.smtp_password),
            "smtpPasswordConfigured": bool(bot.smtp_password),
            "imapHost": bot.imap_host,
            "imapPort": bot.imap_port,
            "websiteWidgetEnabled": bot.website_widget_enabled,
            "websiteWidgetGreeting": bot.website_widget_greeting,
            "lastEmailSyncAt": bot.last_email_sync_at.isoformat() if bot.last_email_sync_at else None,
        },
    }


@router.put("/bots/{bot_id}")
@router.patch("/bots/{bot_id}")
def update_bot(
    bot_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    mapping = {
        "name": "name",
        "system_prompt": "system_prompt",
        "systemPrompt": "system_prompt",
        "ai_model": "ai_model",
        "aiModel": "ai_model",
        "ai_temperature": "ai_temperature",
        "temperature": "ai_temperature",
        "confidence_threshold": "confidence_threshold",
        "confidenceThreshold": "confidence_threshold",
        "is_active": "is_active",
        "isActive": "is_active",
        "telegram_enabled": "telegram_enabled",
        "telegramEnabled": "telegram_enabled",
        "whatsapp_enabled": "whatsapp_enabled",
        "whatsappEnabled": "whatsapp_enabled",
        "whatsapp_phone_number_id": "whatsapp_phone_number_id",
        "whatsappPhoneNumberId": "whatsapp_phone_number_id",
        "whatsapp_webhook_verify_token": "whatsapp_webhook_verify_token",
        "whatsappWebhookVerifyToken": "whatsapp_webhook_verify_token",
        "email_enabled": "email_enabled",
        "emailEnabled": "email_enabled",
        "email_address": "email_address",
        "emailAddress": "email_address",
        "smtp_host": "smtp_host",
        "smtpHost": "smtp_host",
        "smtp_port": "smtp_port",
        "smtpPort": "smtp_port",
        "smtp_user": "smtp_user",
        "smtpUser": "smtp_user",
        "imap_host": "imap_host",
        "imapHost": "imap_host",
        "imap_port": "imap_port",
        "imapPort": "imap_port",
        "website_widget_enabled": "website_widget_enabled",
        "websiteWidgetEnabled": "website_widget_enabled",
        "website_widget_greeting": "website_widget_greeting",
        "websiteWidgetGreeting": "website_widget_greeting",
    }
    for k, attr in mapping.items():
        if k in payload:
            val = payload[k]
            if isinstance(val, str) and attr in ("whatsapp_phone_number_id", "whatsapp_webhook_verify_token", "email_address", "smtp_host", "smtp_user", "imap_host"):
                val = val.strip() or None
            setattr(bot, attr, val)

    # Encrypted secret fields: never overwrite existing DB value with empty/masked placeholders
    raw_tg = payload.get("telegramBotToken") if "telegramBotToken" in payload else payload.get("telegram_bot_token")
    if raw_tg is not None and not _is_masked(raw_tg) and str(raw_tg).strip():
        bot.telegram_bot_token = encrypt_token(str(raw_tg).strip())
        bot.telegram_webhook_configured = False

    raw_wa = payload.get("whatsappAccessToken") if "whatsappAccessToken" in payload else payload.get("whatsapp_access_token")
    if raw_wa is not None and not _is_masked(raw_wa) and str(raw_wa).strip():
        bot.whatsapp_access_token = encrypt_token(str(raw_wa).strip())

    raw_smtp = payload.get("smtpPassword") if "smtpPassword" in payload else payload.get("smtp_password")
    if raw_smtp is not None and not _is_masked(raw_smtp) and str(raw_smtp).strip():
        bot.smtp_password = encrypt_token(str(raw_smtp).strip())

    wa_touched = any(
        k in payload
        for k in (
            "whatsappEnabled",
            "whatsapp_enabled",
            "whatsappPhoneNumberId",
            "whatsapp_phone_number_id",
            "whatsappAccessToken",
            "whatsapp_access_token",
        )
    )
    if wa_touched and bot.whatsapp_enabled:
        wa_token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else ""
        if not bot.whatsapp_phone_number_id or not wa_token:
            raise HTTPException(
                status_code=400,
                detail="WhatsApp Phone Number ID and Access Token are required to enable WhatsApp.",
            )
        wa_check = validate_phone_number(bot.whatsapp_phone_number_id, wa_token)
        if not wa_check.get("ok"):
            raise HTTPException(
                status_code=400,
                detail=wa_check.get("error") or "WhatsApp credential verification failed",
            )

    try:
        db.commit()
        db.refresh(bot)
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to save bot configuration. Please verify input lengths and try again.")
    return {"success": True, "data": {"id": bot.id, "name": bot.name, "isActive": bot.is_active, "telegramTokenConfigured": bool(bot.telegram_bot_token)}}


@router.delete("/bots/{bot_id}")
def delete_bot(bot_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    db.delete(bot)
    db.commit()
    return {"success": True}


# ---------------- Channels ----------------


@router.get("/channels/status")
def channels_status(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    bots = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).all()
    results = []
    for b in bots:
        tg_status = "Disabled"
        tg_info = None
        tg_username = None
        if b.telegram_enabled:
            if not b.telegram_bot_token:
                tg_status = "Not Configured"
            else:
                token = decrypt_token(b.telegram_bot_token)
                me = get_me(token) if token else {"ok": False}
                if me.get("ok"):
                    tg_status = "Connected"
                    uname = (me.get("result") or {}).get("username")
                    tg_username = f"@{uname}" if uname else None
                    tg_info = get_webhook_info(token)
                else:
                    tg_status = "Connection Failed"
        wa_status, _, _ = _resolve_whatsapp_status(b)
        email_status = "Disabled" if not b.email_enabled else ("Connected" if (b.gmail_refresh_token or b.smtp_host) else "Not Configured")
        results.append(
            {
                "botId": b.id,
                "botName": b.name,
                "telegramEnabled": b.telegram_enabled,
                "telegramTokenConfigured": bool(b.telegram_bot_token),
                "telegramStatus": tg_status,
                "telegramBotUsername": tg_username,
                "telegramWebhook": tg_info,
                "whatsappEnabled": b.whatsapp_enabled,
                "whatsappStatus": wa_status,
                "emailEnabled": b.email_enabled,
                "emailStatus": email_status,
                "emailAddress": b.email_address,
            }
        )
    return {"success": True, "data": results}


@router.post("/channels/telegram/connect")
def connect_telegram(
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    bot_id = payload.get("botId") or payload.get("bot_id")
    token = (payload.get("botToken") or payload.get("token") or "").strip()
    if not bot_id or not token:
        raise HTTPException(status_code=400, detail="botId and botToken are required")
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")

    me = get_me(token)
    if not me.get("ok"):
        raise HTTPException(status_code=400, detail="Invalid Telegram bot token")

    bot.telegram_bot_token = encrypt_token(token)
    bot.telegram_enabled = True
    db.commit()

    base = (payload.get("publicBaseUrl") or settings.public_base_url or "").rstrip("/")
    webhook_res = None
    if base.startswith("https://"):
        webhook_url = f"{base}/api/v1/webhooks/telegram/{bot.id}"
        webhook_res = set_webhook(token, webhook_url, secret_token=settings.telegram_webhook_secret or None)

    return {"success": True, "data": {"bot": me.get("result"), "webhook": webhook_res}}


@router.post("/channels/whatsapp/connect")
def connect_whatsapp(
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    from app.modules.auto_resolution.services.whatsapp_service import validate_phone_number

    bot_id = payload.get("botId") or payload.get("bot_id")
    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")

    phone_id = (payload.get("phoneNumberId") or payload.get("phone_number_id") or bot.whatsapp_phone_number_id or settings.WHATSAPP_PHONE_NUMBER_ID or "").strip()
    raw_token = (payload.get("accessToken") or payload.get("access_token") or "").strip()
    if not raw_token or _is_masked(raw_token):
        raw_token = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else settings.WHATSAPP_ACCESS_TOKEN
    if not phone_id or not raw_token:
        raise HTTPException(status_code=400, detail="phoneNumberId and accessToken are required")

    check = validate_phone_number(phone_id, raw_token)
    if not check.get("ok"):
        raise HTTPException(status_code=400, detail=check.get("error") or "WhatsApp credential verification failed")

    bot.whatsapp_phone_number_id = phone_id
    bot.whatsapp_access_token = encrypt_token(raw_token)
    if payload.get("verifyToken") or payload.get("whatsappWebhookVerifyToken"):
        bot.whatsapp_webhook_verify_token = payload.get("verifyToken") or payload.get("whatsappWebhookVerifyToken")
    bot.whatsapp_enabled = True
    db.commit()
    return {"success": True, "data": {"connected": True, "phone": check.get("data")}}


# ---------------- Knowledge Base + Qdrant RAG ----------------


@router.get("/knowledge-base")
def list_kb_docs(
    botId: Optional[str] = Query(None),
    bot_id: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    q = db.query(KnowledgeBaseDoc).filter(KnowledgeBaseDoc.organization_id == auth.organization_id)
    target_bot = botId or bot_id
    if target_bot:
        q = q.filter(KnowledgeBaseDoc.bot_id == target_bot)
    docs = q.order_by(desc(KnowledgeBaseDoc.created_at)).all()
    return {
        "success": True,
        "data": [
            {
                "id": d.id,
                "botId": d.bot_id,
                "title": d.title,
                "type": d.type,
                "sourceType": d.type,
                "sourceUrl": d.source_url,
                "status": "indexed" if d.is_indexed else "pending",
                "isIndexed": bool(d.is_indexed),
                "chunkCount": 1,
                "createdAt": d.created_at.isoformat() if d.created_at else None,
            }
            for d in docs
        ],
    }


@router.post("/knowledge-base")
def create_kb_doc(
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    title = (payload.get("title") or "Untitled Document").strip()
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    target_bot_id = payload.get("botId") or payload.get("bot_id")
    if not target_bot_id:
        default_bot = db.query(BusinessBot).filter(BusinessBot.organization_id == auth.organization_id).first()
        if not default_bot:
            raise HTTPException(status_code=400, detail="botId is required")
        target_bot_id = default_bot.id
    raw_type = (payload.get("sourceType") or payload.get("type") or "document").lower()
    kb_type_map = {"text": "document", "file": "document", "url": "website"}
    kb_type = kb_type_map.get(raw_type, raw_type)
    if kb_type not in {"faq", "document", "pdf", "website", "policy", "product"}:
        kb_type = "document"
    doc = KnowledgeBaseDoc(
        organization_id=auth.organization_id,
        bot_id=target_bot_id,
        title=title,
        type=kb_type,
        source_url=payload.get("sourceUrl") or payload.get("source_url"),
        content=content,
        is_indexed=False,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    # Index into Qdrant with chunking & botId
    try:
        chunks_indexed = index_kb_document(
            doc_id=doc.id,
            organization_id=auth.organization_id,
            bot_id=doc.bot_id,
            title=title,
            content=content,
        )
        if chunks_indexed > 0:
            doc.is_indexed = True
            doc.vector_id = doc.id
            db.commit()
            db.refresh(doc)
    except Exception:
        pass

    return {
        "success": True,
        "data": {
            "id": doc.id,
            "botId": doc.bot_id,
            "title": doc.title,
            "sourceType": doc.type,
            "status": "indexed" if doc.is_indexed else "pending",
            "isIndexed": bool(doc.is_indexed),
        },
    }


@router.delete("/knowledge-base/{doc_id}")
def delete_kb_doc(doc_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    doc = (
        db.query(KnowledgeBaseDoc)
        .filter(KnowledgeBaseDoc.id == doc_id, KnowledgeBaseDoc.organization_id == auth.organization_id)
        .first()
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    delete_kb_vectors(doc_id)
    db.delete(doc)
    db.commit()
    return {"success": True}


@router.post("/knowledge-base/test")
@router.post("/knowledge-base/search")
def test_kb_rag(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    query = (payload.get("query") or payload.get("message") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    bot_id = payload.get("botId") or payload.get("bot_id")
    bot = None
    if bot_id:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
        if not bot:
            raise HTTPException(status_code=404, detail="Bot not found")
    chunks = retrieve_kb_chunks(auth.organization_id, query, top_k=int(payload.get("topK", 5)), bot_id=bot_id)
    result = generate_gemini_reply(
        user_message=query,
        system_prompt=(bot.system_prompt if bot and bot.system_prompt else "You are a helpful AI customer support assistant."),
        model=(bot.ai_model if bot and bot.ai_model else None),
        temperature=(float(bot.ai_temperature) if bot and bot.ai_temperature is not None else 0.4),
        chunks=chunks,
        history=payload.get("history") if isinstance(payload.get("history"), list) else None,
    )
    return {
        "success": True,
        "data": {
            "query": query,
            "answer": result.get("text", ""),
            "chunks": chunks,
            "modelUsed": result.get("model"),
            "groundedInKnowledgeBase": bool(chunks),
            "latencyMs": result.get("latencyMs"),
        },
    }


@router.post("/knowledge-base/test/stream")
def stream_kb_rag(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    query = (payload.get("query") or payload.get("message") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="message is required")
    bot_id = payload.get("botId") or payload.get("bot_id")
    bot = None
    if bot_id:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id, BusinessBot.organization_id == auth.organization_id).first()
        if not bot:
            raise HTTPException(status_code=404, detail="Bot not found")

    chunks = retrieve_kb_chunks(auth.organization_id, query, top_k=int(payload.get("topK", 5)), bot_id=bot_id)
    system_prompt = bot.system_prompt if bot and bot.system_prompt else "You are a helpful AI customer support assistant."
    model = bot.ai_model if bot and bot.ai_model else None
    temperature = float(bot.ai_temperature) if bot and bot.ai_temperature is not None else 0.4
    history = payload.get("history") if isinstance(payload.get("history"), list) else None

    def event_stream():
        for event_name, data in stream_gemini_reply(
            system_prompt=system_prompt,
            user_message=query,
            model=model,
            chunks=chunks,
            history=history,
            temperature=temperature,
        ):
            yield f"event: {event_name}\ndata: {json.dumps(data)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------- Conversations Handoff / Resolve ----------------


@router.patch("/conversations/{conv_id}")
@router.put("/conversations/{conv_id}")
def update_conversation(
    conv_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    for field in ["status", "priority", "assigned_agent_id"]:
        if field in payload:
            setattr(conv, field, payload[field])
    db.commit()
    return {"success": True}


@router.post("/conversations/{conv_id}/handoff")
def handoff_conversation(conv_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.status = "human_handoff"
    conv.assigned_agent_id = auth.user_id
    db.commit()
    return {"success": True, "data": {"id": conv.id, "status": conv.status}}


@router.post("/conversations/{conv_id}/resolve")
def resolve_conversation(conv_id: str, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conv_id, Conversation.organization_id == auth.organization_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.status = "resolved"
    conv.resolved_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "data": {"id": conv.id, "status": conv.status}}


# ---------------- Tickets CRUD ----------------


@router.post("/tickets")
def create_ticket(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    ticket = Ticket(
        organization_id=auth.organization_id,
        customer_id=payload.get("customerId") or payload.get("customer_id") or "",
        conversation_id=payload.get("conversationId") or payload.get("conversation_id"),
        ticket_number=f"TKT-{int(datetime.now(timezone.utc).timestamp())}",
        subject=payload.get("subject", "Support Request"),
        description=payload.get("description", ""),
        status=payload.get("status", "open"),
        priority=payload.get("priority", "medium"),
        assigned_agent_id=payload.get("assignedAgentId"),
    )
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return {"success": True, "data": {"id": ticket.id, "ticketNumber": ticket.ticket_number, "status": ticket.status}}


@router.patch("/tickets/{ticket_id}")
@router.put("/tickets/{ticket_id}")
def update_ticket(
    ticket_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    ticket = db.query(Ticket).filter(Ticket.id == ticket_id, Ticket.organization_id == auth.organization_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    for field in ["status", "priority", "subject", "description", "assigned_agent_id"]:
        if field in payload:
            setattr(ticket, field, payload[field])
    if payload.get("status") == "resolved":
        ticket.resolved_at = datetime.now(timezone.utc)
    elif payload.get("status") == "closed":
        ticket.closed_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True}


# ---------------- SMTP + Auto-IMAP ----------------


@router.post("/email-settings/smtp/{smtp_id}/test")
def test_smtp_account(
    smtp_id: str,
    payload: dict[str, Any],
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
):
    acc = (
        db.query(SmtpAccount)
        .filter(SmtpAccount.id == smtp_id, SmtpAccount.organization_id == auth.organization_id)
        .first()
    )
    if not acc:
        raise HTTPException(status_code=404, detail="SMTP account not found")
    to_email = payload.get("testRecipient") or payload.get("to") or acc.from_email
    try:
        send_with_smtp_account(
            acc,
            to_email=to_email,
            subject="Aminoid AI – SMTP Connection Test",
            text="Your SMTP configuration is working with the Python FastAPI backend.",
        )
    except Exception as exc:
        acc.last_tested_at = datetime.now(timezone.utc)
        acc.last_test_succeeded = False
        db.commit()
        raise HTTPException(status_code=400, detail=f"SMTP Failed: {exc}")
    imap_host = derive_imap_host(acc.host, acc.from_email)
    imap_ok = False
    if imap_host:
        try:
            pwd = decrypt_smtp_password(acc.encrypted_password)
            with imaplib.IMAP4_SSL(imap_host, 993) as client:
                client.login(acc.username, pwd)
                imap_ok = True
        except Exception:
            imap_ok = False
    acc.last_tested_at = datetime.now(timezone.utc)
    acc.last_test_succeeded = True
    db.commit()
    return {"success": True, "data": {"smtp": True, "imapHost": imap_host, "imapVerified": imap_ok}}


# ---------------- Analytics & Workflows ----------------


@router.get("/analytics/overview")
def analytics_overview(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    org_id = auth.organization_id
    total_convs = db.query(func.count(Conversation.id)).filter(Conversation.organization_id == org_id).scalar() or 0
    resolved_convs = (
        db.query(func.count(Conversation.id))
        .filter(Conversation.organization_id == org_id, Conversation.status == "resolved")
        .scalar()
        or 0
    )
    ai_logs = db.query(func.count(AiResponseLog.id)).filter(AiResponseLog.organization_id == org_id).scalar() or 0
    total_msgs = (
        db.query(func.count(Message.id))
        .join(Conversation, Conversation.id == Message.conversation_id)
        .filter(Conversation.organization_id == org_id)
        .scalar()
        or 0
    )
    return {
        "success": True,
        "data": {
            "totalConversations": total_convs,
            "resolvedConversations": resolved_convs,
            "aiResponsesCount": ai_logs,
            "totalMessages": total_msgs,
        },
    }


@router.get("/workflows")
def list_workflows(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    rows = db.query(Workflow).filter(Workflow.organization_id == auth.organization_id).all()
    return {
        "success": True,
        "data": [
            {
                "id": w.id,
                "name": w.name,
                "triggerType": w.trigger_type,
                "conditions": w.conditions,
                "actions": w.actions,
                "isActive": w.is_active,
            }
            for w in rows
        ],
    }


@router.post("/workflows")
def create_workflow(payload: dict[str, Any], auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    wf = Workflow(
        organization_id=auth.organization_id,
        name=payload.get("name", "Workflow"),
        trigger_type=payload.get("triggerType") or payload.get("trigger_type") or "message_received",
        conditions=payload.get("conditions", {}),
        actions=payload.get("actions", []),
        is_active=bool(payload.get("isActive", True)),
    )
    db.add(wf)
    db.commit()
    db.refresh(wf)
    return {"success": True, "data": {"id": wf.id, "name": wf.name}}
