from datetime import datetime, timezone
from typing import Any, Dict, Optional
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.security import decrypt_token
from app.integrations.gemini_rag import generate_gemini_reply, retrieve_kb_chunks
from app.models.core_ar import BusinessBot, Conversation, Customer, Message, Ticket
from app.modules.auto_resolution.services import email_service, telegram_service, whatsapp_service
from app.sockets.sio import emit_realtime


def _infer_intent(text: str, chunks: list[dict[str, Any]]) -> str:
    low = (text or "").strip().lower()
    if not low:
        return "general_inquiry"
    if any(w in low for w in ("price", "pricing", "cost", "plan", "subscription", "fee")):
        return "pricing_inquiry"
    if any(w in low for w in ("refund", "cancel", "issue", "problem", "error", "broken", "help", "support")):
        return "support_request"
    if any(w in low for w in ("demo", "trial", "book", "schedule", "appointment")):
        return "demo_request"
    if chunks:
        return "product_inquiry"
    if low in ("hi", "hello", "hey", "hii", "vanakkam", "good morning", "good evening"):
        return "greeting"
    return "general_inquiry"


def dispatch_outbound_message(db: Session, conversation: Conversation, message: Message) -> None:
    customer = db.query(Customer).filter(Customer.id == conversation.customer_id).first()
    bot = db.query(BusinessBot).filter(BusinessBot.id == conversation.bot_id).first()
    if not customer or not bot:
        message.status = "failed"
        db.commit()
        return

    try:
        if conversation.channel == "telegram":
            if not bot.telegram_bot_token:
                message.status = "failed"
            else:
                tg_tok = decrypt_token(bot.telegram_bot_token)
                res = telegram_service.send_message_detailed(tg_tok, customer.channel_user_id, message.content)
                if res.get("ok") and (res.get("result") or {}).get("message_id"):
                    message.external_id = str(res["result"]["message_id"])
                    message.status = "sent"
                else:
                    message.status = "failed"
        elif conversation.channel == "whatsapp":
            phone_id = bot.whatsapp_phone_number_id or settings.WHATSAPP_PHONE_NUMBER_ID
            wa_tok = decrypt_token(bot.whatsapp_access_token) if bot.whatsapp_access_token else settings.WHATSAPP_ACCESS_TOKEN
            if not phone_id or not wa_tok:
                message.status = "failed"
            else:
                wa_res = whatsapp_service.send_text_message(
                    phone_id, wa_tok, customer.channel_user_id, message.content
                )
                if wa_res.get("ok") and wa_res.get("messageId"):
                    message.external_id = wa_res["messageId"]
                    message.status = "sent"
                else:
                    print(f"[WhatsApp] Outbound send failed (conv={conversation.id}): {wa_res.get('error')}")
                    message.status = "failed"
        elif conversation.channel == "email":
            to_addr = customer.email or customer.channel_user_id
            base_subj = conversation.subject or "your message"
            subj = base_subj if base_subj.lower().startswith("re:") else f"Re: {base_subj}"
            msg_id = email_service.send_via_smtp(
                db, bot, to_email=to_addr, subject=subj, text=message.content, in_reply_to=conversation.external_thread_id
            )
            if msg_id:
                message.external_id = msg_id
                message.status = "sent"
            else:
                message.status = "failed"
        db.commit()
    except Exception:
        message.status = "failed"
        db.commit()


def ingest_channel_message(
    db: Session,
    *,
    organization_id: str,
    bot_id: Optional[str],
    channel: str,
    channel_user_id: str,
    customer_name: Optional[str] = None,
    customer_email: Optional[str] = None,
    content: str,
    external_id: Optional[str] = None,
    external_thread_id: Optional[str] = None,
    subject: Optional[str] = None,
) -> Dict[str, Any]:
    bot = (
        db.query(BusinessBot).filter(BusinessBot.id == bot_id).first()
        if bot_id
        else db.query(BusinessBot).filter(BusinessBot.organization_id == organization_id, BusinessBot.is_active == True).first()
    )
    if not bot:
        raise ValueError("No active BusinessBot found for organization")

    customer = (
        db.query(Customer)
        .filter(
            Customer.organization_id == organization_id,
            Customer.channel == channel,
            Customer.channel_user_id == channel_user_id,
        )
        .first()
    )
    if not customer:
        customer = Customer(
            organization_id=organization_id,
            name=customer_name,
            email=customer_email or (channel_user_id if channel == "email" else None),
            phone=(channel_user_id if channel == "whatsapp" else None),
            channel=channel,
            channel_user_id=channel_user_id,
        )
        db.add(customer)
        db.commit()
        db.refresh(customer)
    else:
        changed = False
        if customer_name and not customer.name:
            customer.name = customer_name
            changed = True
        if customer_email and not customer.email:
            customer.email = customer_email
            changed = True
        if channel == "whatsapp" and not customer.phone:
            customer.phone = channel_user_id
            changed = True
        if changed:
            db.commit()

    conversation = None
    if channel == "email" and external_thread_id:
        conversation = (
            db.query(Conversation)
            .filter(
                Conversation.organization_id == organization_id,
                Conversation.customer_id == customer.id,
                Conversation.external_thread_id == external_thread_id,
            )
            .first()
        )
    if not conversation:
        conversation = (
            db.query(Conversation)
            .filter(
                Conversation.organization_id == organization_id,
                Conversation.bot_id == bot.id,
                Conversation.customer_id == customer.id,
                Conversation.status != "closed",
            )
            .order_by(Conversation.last_message_at.desc())
            .first()
        )
    if not conversation:
        conversation = Conversation(
            organization_id=organization_id,
            bot_id=bot.id,
            customer_id=customer.id,
            channel=channel,
            status="open",
            last_message_at=datetime.now(timezone.utc),
            external_thread_id=external_thread_id,
            subject=subject,
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)

    if external_id:
        dup = (
            db.query(Message)
            .filter(Message.conversation_id == conversation.id, Message.external_id == external_id)
            .first()
        )
        if dup:
            return {"conversationId": conversation.id, "duplicate": True, "status": conversation.status}

    inbound_msg = Message(
        conversation_id=conversation.id,
        sender="customer",
        content=content,
        external_id=external_id,
        status="sent",
    )
    db.add(inbound_msg)
    db.commit()
    emit_realtime(
        "new_message",
        {"conversationId": conversation.id, "message": {"id": inbound_msg.id, "sender": "customer", "content": content}},
        organization_id=organization_id,
        conversation_id=conversation.id,
    )

    # Respect human-agent takeover
    if conversation.assigned_agent_id or conversation.status == "human_takeover":
        conversation.last_message_at = datetime.now(timezone.utc)
        db.commit()
        emit_realtime("conversation_updated", {"conversationId": conversation.id}, organization_id=organization_id, conversation_id=conversation.id)
        return {"conversationId": conversation.id, "status": conversation.status, "humanTakeover": True}

    prev_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conversation.id, Message.id != inbound_msg.id)
        .order_by(Message.created_at.desc())
        .limit(8)
        .all()
    )
    history = [
        {"role": "user" if m.sender == "customer" else "assistant", "content": m.content or ""}
        for m in reversed(prev_msgs)
        if m.content
    ]

    chunks = retrieve_kb_chunks(organization_id, content, top_k=5, bot_id=bot.id)
    ai_res = generate_gemini_reply(
        system_prompt=bot.system_prompt,
        user_message=content,
        model=bot.ai_model,
        chunks=chunks,
        history=history,
        temperature=bot.ai_temperature,
    )
    confidence = 0.9 if chunks else 0.78
    should_escalate = confidence < (bot.confidence_threshold or 0.7)
    detected_intent = _infer_intent(content, chunks)

    ai_msg = Message(
        conversation_id=conversation.id,
        sender="ai",
        content=ai_res["text"] or "Thank you for reaching out. A support representative will follow up shortly.",
        confidence_score=confidence,
        status="pending",
    )
    db.add(ai_msg)
    conversation.last_message_at = datetime.now(timezone.utc)
    conversation.intent = detected_intent
    conversation.status = "escalated" if should_escalate else "ai_handled"
    db.commit()
    db.refresh(ai_msg)

    dispatch_outbound_message(db, conversation, ai_msg)
    emit_realtime(
        "new_message",
        {"conversationId": conversation.id, "message": {"id": ai_msg.id, "sender": "ai", "content": ai_msg.content, "status": ai_msg.status}},
        organization_id=organization_id,
        conversation_id=conversation.id,
    )
    emit_realtime("conversation_updated", {"conversationId": conversation.id}, organization_id=organization_id, conversation_id=conversation.id)

    if should_escalate:
        existing_ticket = db.query(Ticket).filter(Ticket.conversation_id == conversation.id).first()
        if not existing_ticket:
            db.add(
                Ticket(
                    organization_id=organization_id,
                    conversation_id=conversation.id,
                    customer_id=customer.id,
                    subject=subject or "Customer Inquiry Escalation",
                    description=content[:500],
                    status="open",
                    priority="medium",
                )
            )
            db.commit()

    return {
        "conversationId": conversation.id,
        "status": conversation.status,
        "aiMessageId": ai_msg.id,
        "deliveryStatus": ai_msg.status,
        "chunksRetrieved": ai_res["chunksRetrieved"],
    }
