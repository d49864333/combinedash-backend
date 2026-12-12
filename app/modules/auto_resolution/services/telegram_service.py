from typing import Any, Dict, Optional
import httpx


def _api_url(token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{token}/{method}"


def telegram_request_sync(token: str, method: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    try:
        with httpx.Client(timeout=15.0) as client:
            if payload is not None:
                resp = client.post(_api_url(token, method), json=payload)
            else:
                resp = client.get(_api_url(token, method))
            data = resp.json()
            if not resp.is_success or data.get("ok") is False:
                return {"ok": False, "error": data.get("description") or f"Telegram API HTTP {resp.status_code}"}
            return {"ok": True, "result": data.get("result")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def get_me(token: str) -> Dict[str, Any]:
    return telegram_request_sync(token, "getMe")


def get_webhook_info(token: str) -> Dict[str, Any]:
    return telegram_request_sync(token, "getWebhookInfo")


def set_webhook(token: str, webhook_url: str, secret_token: Optional[str] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"url": webhook_url, "allowed_updates": ["message"]}
    if secret_token:
        payload["secret_token"] = secret_token
    return telegram_request_sync(token, "setWebhook", payload)


def delete_webhook(token: str) -> Dict[str, Any]:
    return telegram_request_sync(token, "deleteWebhook", {})


def send_message_detailed(token: str, chat_id: str | int, text: str) -> Dict[str, Any]:
    return telegram_request_sync(token, "sendMessage", {"chat_id": chat_id, "text": text})


def built_in_command_reply(command_name: str, bot_name: str) -> Optional[str]:
    cmd = (command_name or "").lower()
    if cmd == "start":
        return f"Welcome to {bot_name}! Send me a question and I'll be happy to help."
    if cmd == "help":
        return f"You're chatting with {bot_name}. Just type your question and our AI assistant (or a support agent) will respond."
    return None


def parse_update(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    msg = update.get("message")
    if not msg or not (msg.get("chat") or {}).get("id"):
        return None
    text = msg.get("text") or msg.get("caption")
    command = None
    if isinstance(msg.get("text"), str) and msg["text"].startswith("/"):
        parts = msg["text"].strip().split()
        raw_cmd = parts[0][1:].split("@")[0].lower()
        command = {"name": raw_cmd, "args": " ".join(parts[1:])}

    frm = msg.get("from") or {}
    from_name = " ".join(p for p in [frm.get("first_name"), frm.get("last_name")] if p) or None
    return {
        "telegram_message_id": msg.get("message_id"),
        "chat_id": msg["chat"]["id"],
        "chat_type": (msg.get("chat") or {}).get("type") or "private",
        "from_user_id": frm.get("id"),
        "from_name": from_name,
        "from_username": frm.get("username"),
        "text": text,
        "command": command,
    }
