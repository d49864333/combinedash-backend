from datetime import datetime, timezone
from typing import Any, Dict, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config.settings import settings
from app.core.security import decrypt_token
from app.database.session import SessionLocal, get_db
from app.models.core_ar import BusinessBot, Campaign, CampaignRecipient, Contact, Message
from app.modules.auto_resolution.services import telegram_service, whatsapp_service
from app.modules.auto_resolution.services.conversation_service import ingest_channel_message
from app.sockets.sio import emit_realtime

router = APIRouter(tags=["Webhooks"])


def _sync_existing_telegram_contact(db: Session, bot: BusinessBot, parsed: Dict[str, Any]) -> None:
    chat_id_str = str(parsed["chat_id"])
    now_iso = datetime.now(timezone.utc).isoformat()
    uname = (parsed.get("from_username") or "").strip()
    org_contacts = db.query(Contact).filter(Contact.organization_id == bot.organization_id).all()
    matched = [
        c for c in org_contacts
        if isinstance(c.custom_fields, dict)
        and (
            str(c.custom_fields.get("telegramChatId") or "") == chat_id_str
            or (uname and str(c.custom_fields.get("telegramUsername") or "").lstrip("@").lower() == uname.lstrip("@").lower())
        )
    ]
    for c in matched:
        cf = dict(c.custom_fields)
        cf["telegramChatId"] = chat_id_str
        cf["telegramLastInteractionAt"] = now_iso
        cf["telegramBlocked"] = False
        if uname:
            cf["telegramUsername"] = uname
        cf["telegramBotId"] = bot.id
        cf["telegramBotName"] = bot.name
        c.custom_fields = cf
        flag_modified(c, "custom_fields")
    if matched:
        db.commit()
        emit_realtime("contact_updated", {"contactId": matched[0].id}, organization_id=bot.organization_id)


def _process_telegram_bg(bot_id: str, update: Dict[str, Any]) -> None:
    db = SessionLocal()
    try:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
        if not bot or not bot.is_active or not bot.telegram_enabled or not bot.telegram_bot_token:
            return
        parsed = telegram_service.parse_update(update)
        if not parsed:
            return
        _sync_existing_telegram_contact(db, bot, parsed)
        display_name = parsed.get("from_name") or (f"@{parsed['from_username']}" if parsed.get("from_username") else None)
        ingest_channel_message(
            db,
            organization_id=bot.organization_id,
            bot_id=bot.id,
            channel="telegram",
            channel_user_id=str(parsed["chat_id"]),
            customer_name=display_name,
            content=parsed.get("text") or "",
            external_id=str(parsed["telegram_message_id"]),
        )
    finally:
        db.close()


def _process_whatsapp_bg(bot_id: str, parsed: Dict[str, Any]) -> None:
    db = SessionLocal()
    try:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
        if not bot or not bot.is_active or not bot.whatsapp_enabled:
            return

        for m in parsed.get("messages") or []:
            wa_msg_id = m.get("wa_message_id")
            if wa_msg_id and db.query(Message).filter(Message.external_id == str(wa_msg_id)).first():
                continue
            ingest_channel_message(
                db,
                organization_id=bot.organization_id,
                bot_id=bot.id,
                channel="whatsapp",
                channel_user_id=str(m["from"]),
                customer_name=m.get("contact_name"),
                content=m.get("text") or "[media]",
                external_id=str(wa_msg_id) if wa_msg_id else None,
            )

        now = datetime.now(timezone.utc)
        for st in parsed.get("statuses") or []:
            wa_id = st.get("wa_message_id")
            new_status = (st.get("status") or "").lower()
            if not wa_id or new_status not in ("sent", "delivered", "read", "failed"):
                continue

            msg_row = db.query(Message).filter(Message.external_id == str(wa_id)).first()
            if msg_row:
                msg_row.status = new_status
                emit_realtime(
                    "message_status",
                    {"conversationId": msg_row.conversation_id, "messageId": msg_row.id, "status": new_status},
                    organization_id=bot.organization_id,
                    conversation_id=msg_row.conversation_id,
                )

            recip = db.query(CampaignRecipient).filter(CampaignRecipient.external_message_id == str(wa_id)).first()
            if recip:
                recip.status = new_status
                if new_status == "delivered" and not recip.delivered_at:
                    recip.delivered_at = now
                elif new_status == "read" and not recip.read_at:
                    recip.read_at = now
                elif new_status == "failed" and st.get("error_message"):
                    recip.error_message = str(st["error_message"])[:490]

                camp = db.query(Campaign).filter(Campaign.id == recip.campaign_id).first()
                if camp:
                    camp.delivered_count = db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status.in_(["delivered", "read", "replied"])).count()
                    camp.read_count = db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status.in_(["read", "replied"])).count()
                    camp.failed_count = db.query(CampaignRecipient).filter(CampaignRecipient.campaign_id == camp.id, CampaignRecipient.status == "failed").count()

        db.commit()
    finally:
        db.close()


@router.post("/telegram/{bot_id}")
async def receive_telegram_webhook(
    bot_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if settings.TELEGRAM_WEBHOOK_SECRET and x_telegram_bot_api_secret_token != settings.TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret token")

    bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    if not bot.is_active or not bot.telegram_enabled:
        return PlainTextResponse("ok", status_code=200)

    body = await request.json()
    background_tasks.add_task(_process_telegram_bg, bot.id, body)
    return PlainTextResponse("ok", status_code=200)


@router.get("/whatsapp")
@router.get("/whatsapp/{bot_id}")
def verify_whatsapp_webhook(
    bot_id: Optional[str] = None,
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
    db: Session = Depends(get_db),
):
    expected_tokens = [settings.WHATSAPP_VERIFY_TOKEN]
    if bot_id:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
        if bot and bot.whatsapp_webhook_verify_token:
            expected_tokens.insert(0, bot.whatsapp_webhook_verify_token)
    for exp in expected_tokens:
        if exp:
            challenge = whatsapp_service.verify_subscription(hub_mode, hub_verify_token, hub_challenge, exp)
            if challenge is not None:
                return PlainTextResponse(challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/whatsapp")
@router.post("/whatsapp/{bot_id}")
async def receive_whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    bot_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    raw = await request.body()
    if not whatsapp_service.verify_signature(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = await request.json()
    parsed = whatsapp_service.parse_webhook_payload(payload)

    bot = None
    if bot_id:
        bot = db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
    else:
        phone_ids = {m.get("phone_number_id") for m in parsed.get("messages") or [] if m.get("phone_number_id")}
        if phone_ids:
            bot = db.query(BusinessBot).filter(BusinessBot.whatsapp_phone_number_id.in_(list(phone_ids)), BusinessBot.whatsapp_enabled == True).first()
        if not bot:
            bot = db.query(BusinessBot).filter(BusinessBot.whatsapp_enabled == True, BusinessBot.is_active == True).first()

    if not bot or not bot.whatsapp_enabled:
        return PlainTextResponse("EVENT_RECEIVED", status_code=200)

    background_tasks.add_task(_process_whatsapp_bg, bot.id, parsed)
    return PlainTextResponse("EVENT_RECEIVED", status_code=200)
