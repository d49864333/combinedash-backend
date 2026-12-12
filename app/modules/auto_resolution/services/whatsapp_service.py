import hashlib
import hmac
import re
from typing import Any, Dict, List, Optional
import httpx

from app.config.settings import settings

META_ERROR_HINTS: Dict[int, str] = {
    190: "Invalid or expired WhatsApp access token. Generate a fresh token in Meta Developer Dashboard and reconnect.",
    131030: "Recipient phone number is not in Meta's allowed test recipient list. Add & verify the recipient number in Meta API Setup.",
    131026: "Message undeliverable. The recipient number is not registered on WhatsApp or cannot receive messages.",
    131047: "24-hour customer service window expired. Send an approved WhatsApp template (such as hello_world) to re-engage.",
    132001: "WhatsApp template does not exist or language code does not match an approved template.",
    131049: "Meta prevented message delivery to maintain a healthy ecosystem engagement.",
}


def _graph_url(path: str) -> str:
    ver = settings.whatsapp_api_version
    return f"https://graph.facebook.com/{ver}/{path.lstrip('/')}"


def normalize_phone_e164(phone: str) -> str:
    digits = re.sub(r"\D", "", (phone or "").strip())
    return digits


def map_meta_error(resp_json: Dict[str, Any], status_code: int) -> tuple[Optional[int], str]:
    err = resp_json.get("error") if isinstance(resp_json, dict) else None
    if not isinstance(err, dict):
        return None, f"Meta WhatsApp API error (HTTP {status_code})"
    code = err.get("code")
    raw_msg = err.get("error_user_msg") or err.get("message") or f"Meta API HTTP {status_code}"
    hint = META_ERROR_HINTS.get(code) if isinstance(code, int) else None
    msg = f"[{code}] {raw_msg}" + (f" — {hint}" if hint else "")
    return code, msg


def verify_subscription(mode: Optional[str], verify_token: Optional[str], challenge: Optional[str], expected: str) -> Optional[str]:
    if mode == "subscribe" and verify_token == expected and challenge is not None:
        return challenge
    return None


def verify_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    secret = settings.whatsapp_app_secret
    if not secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def parse_webhook_payload(body: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    messages: List[Dict[str, Any]] = []
    statuses: List[Dict[str, Any]] = []
    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            val = change.get("value") or {}
            metadata = val.get("metadata") or {}
            phone_number_id = metadata.get("phone_number_id")
            contacts = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in (val.get("contacts") or [])}
            for msg in val.get("messages") or []:
                mtype = msg.get("type") or "text"
                text_body = (msg.get("text") or {}).get("body")
                if not text_body and mtype == "interactive":
                    inter = msg.get("interactive") or {}
                    text_body = (inter.get("button_reply") or {}).get("title") or (inter.get("list_reply") or {}).get("title")
                elif not text_body and mtype == "button":
                    text_body = (msg.get("button") or {}).get("text")
                elif not text_body and mtype in ("image", "video", "document"):
                    text_body = (msg.get(mtype) or {}).get("caption") or f"[{mtype}]"
                messages.append(
                    {
                        "wa_message_id": msg.get("id"),
                        "from": msg.get("from"),
                        "phone_number_id": phone_number_id,
                        "contact_name": contacts.get(msg.get("from")),
                        "text": text_body or "",
                        "media_type": mtype if mtype != "text" else None,
                    }
                )
            for st in val.get("statuses") or []:
                errs = st.get("errors") or []
                first_err = errs[0] if errs else {}
                err_code = first_err.get("code")
                err_msg = first_err.get("error_data", {}).get("details") or first_err.get("message") or first_err.get("title")
                if err_code and err_code in META_ERROR_HINTS and err_msg:
                    err_msg = f"[{err_code}] {err_msg} — {META_ERROR_HINTS[err_code]}"
                statuses.append(
                    {
                        "wa_message_id": st.get("id"),
                        "status": st.get("status"),
                        "recipient_id": st.get("recipient_id"),
                        "error_code": err_code,
                        "error_message": err_msg,
                    }
                )
    return {"messages": messages, "statuses": statuses}


def validate_phone_number(phone_number_id: str, access_token: str) -> Dict[str, Any]:
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                _graph_url(phone_number_id),
                params={"fields": "id,display_phone_number,verified_name,quality_rating"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            data = resp.json()
            if not resp.is_success:
                code, msg = map_meta_error(data, resp.status_code)
                return {"ok": False, "errorCode": code, "error": msg}
            return {"ok": True, "data": data}
    except Exception as exc:
        return {"ok": False, "errorCode": None, "error": str(exc)}


def fetch_templates(waba_id: str, access_token: str) -> Dict[str, Any]:
    if not waba_id:
        return {"ok": False, "error": "WHATSAPP_BUSINESS_ACCOUNT_ID is not configured"}
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                _graph_url(f"{waba_id}/message_templates"),
                params={"fields": "name,language,status,category,components", "limit": 100},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            data = resp.json()
            if not resp.is_success:
                code, msg = map_meta_error(data, resp.status_code)
                return {"ok": False, "errorCode": code, "error": msg}
            return {"ok": True, "templates": data.get("data") or []}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _post_whatsapp_message(phone_number_id: str, access_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                _graph_url(f"{phone_number_id}/messages"),
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                json=payload,
            )
            data = resp.json()
            if not resp.is_success:
                code, msg = map_meta_error(data, resp.status_code)
                return {"ok": False, "messageId": None, "errorCode": code, "error": msg}
            msg_id = (data.get("messages") or [{}])[0].get("id")
            return {"ok": bool(msg_id), "messageId": msg_id, "errorCode": None, "error": None, "raw": data}
    except Exception as exc:
        return {"ok": False, "messageId": None, "errorCode": None, "error": str(exc)}


def send_text_message(phone_number_id: str, access_token: str, to: str, text: str) -> Dict[str, Any]:
    recipient = normalize_phone_e164(to)
    return _post_whatsapp_message(
        phone_number_id,
        access_token,
        {"messaging_product": "whatsapp", "recipient_type": "individual", "to": recipient, "type": "text", "text": {"body": text}},
    )


def send_template_message(
    phone_number_id: str,
    access_token: str,
    to: str,
    template_name: str = "hello_world",
    language_code: str = "en_US",
    components: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    recipient = normalize_phone_e164(to)
    tpl: Dict[str, Any] = {"name": template_name, "language": {"code": language_code}}
    if components:
        tpl["components"] = components
    return _post_whatsapp_message(
        phone_number_id,
        access_token,
        {"messaging_product": "whatsapp", "to": recipient, "type": "template", "template": tpl},
    )


def send_media_message(
    phone_number_id: str,
    access_token: str,
    to: str,
    media_type: str,
    media_url: str,
    caption: Optional[str] = None,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    recipient = normalize_phone_e164(to)
    mtype = media_type.lower()
    if mtype not in ("image", "video", "document"):
        return {"ok": False, "messageId": None, "errorCode": None, "error": f"Unsupported WhatsApp media type: {media_type}"}
    media_obj: Dict[str, Any] = {"link": media_url}
    if caption and mtype in ("image", "video", "document"):
        media_obj["caption"] = caption
    if filename and mtype == "document":
        media_obj["filename"] = filename
    return _post_whatsapp_message(
        phone_number_id,
        access_token,
        {"messaging_product": "whatsapp", "to": recipient, "type": mtype, mtype: media_obj},
    )
