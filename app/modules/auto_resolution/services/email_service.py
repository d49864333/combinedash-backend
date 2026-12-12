import email as std_email
import imaplib
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from app.core.security import decrypt_smtp_password
from app.models.core_ar import BusinessBot, SmtpAccount


def derive_imap_host(smtp_host: Optional[str], addr: Optional[str]) -> Optional[str]:
    h = (smtp_host or "").strip().lower()
    e = (addr or "").strip().lower()
    if "gmail.com" in h or e.endswith("@gmail.com") or e.endswith("@googlemail.com"):
        return "imap.gmail.com"
    if "office365.com" in h or "outlook.com" in h or e.endswith("@outlook.com") or e.endswith("@hotmail.com"):
        return "outlook.office365.com"
    if "yahoo.com" in h or e.endswith("@yahoo.com"):
        return "imap.mail.yahoo.com"
    if "zoho.com" in h:
        return "imap.zoho.com"
    if h.startswith("smtp."):
        return f"imap.{h[5:]}"
    return None


def strip_html(html: str) -> str:
    txt = re.sub(r"<style[\s\S]*?</style>", " ", html, flags=re.I)
    txt = re.sub(r"<script[\s\S]*?</script>", " ", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", txt).strip()


def is_automated_or_self_email(from_email: str, own_emails: List[str], msg: std_email.message.Message) -> Optional[str]:
    frm = (from_email or "").strip().lower()
    if not frm or frm == "unknown@unknown":
        return "missing-sender"
    if any(own and own.strip().lower() == frm for own in own_emails):
        return "self-email"
    if re.match(r"^(mailer-daemon|postmaster|noreply|no-reply|donotreply|do-not-reply|bounces?)@", frm, re.I):
        return "system-or-noreply-sender"
    auto_sub = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return f"auto-submitted:{auto_sub}"
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return "x-autoreply"
    prec = (msg.get("Precedence") or "").strip().lower()
    if prec in ("bulk", "junk", "list"):
        return f"precedence:{prec}"
    if msg.get("List-Id") or msg.get("List-Unsubscribe"):
        return "mailing-list"
    return None


def _resolve_smtp_account_creds(db: Session, organization_id: str) -> Optional[Dict[str, Any]]:
    acc = (
        db.query(SmtpAccount)
        .filter(SmtpAccount.organization_id == organization_id, SmtpAccount.is_default == True)
        .first()
        or db.query(SmtpAccount).filter(SmtpAccount.organization_id == organization_id).first()
    )
    if not acc:
        return None
    password = decrypt_smtp_password(acc.encrypted_password)
    return {
        "account": acc,
        "host": acc.host,
        "port": acc.port,
        "secure": acc.secure,
        "username": acc.username,
        "password": password,
        "from_email": acc.from_email,
        "from_name": acc.from_name,
        "reply_to": acc.reply_to_email,
    }


def _deliver_smtp_message(
    *,
    host: str,
    port: int,
    secure: bool,
    username: str,
    password: str,
    from_email: str,
    from_name: Optional[str],
    reply_to: Optional[str],
    to_email: str,
    subject: str,
    text: str,
    html: Optional[str] = None,
    in_reply_to: Optional[str] = None,
) -> str:
    mailbox_email = username if "@" in str(username) else from_email
    msg = EmailMessage()
    msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
    if from_email and mailbox_email and from_email.lower() != mailbox_email.lower():
        msg["Sender"] = mailbox_email
    msg["To"] = to_email
    msg["Reply-To"] = reply_to if (reply_to and reply_to.lower() != to_email.lower()) else mailbox_email
    msg["Subject"] = subject
    msg_id = make_msgid(domain=mailbox_email.split("@")[-1] if "@" in mailbox_email else None)
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    use_ssl = int(port) == 465 or (bool(secure) and int(port) != 587)
    if use_ssl:
        with smtplib.SMTP_SSL(host, int(port), timeout=15) as server:
            server.login(username, password)
            refused = server.send_message(msg)
    else:
        with smtplib.SMTP(host, int(port), timeout=15) as server:
            server.starttls()
            server.login(username, password)
            refused = server.send_message(msg)
    if refused:
        raise ValueError(f"SMTP refused recipient(s): {refused}")
    return msg_id


def send_with_smtp_account(
    acc: SmtpAccount,
    *,
    to_email: str,
    subject: str,
    text: str,
    html: Optional[str] = None,
    in_reply_to: Optional[str] = None,
) -> str:
    password = decrypt_smtp_password(acc.encrypted_password)
    return _deliver_smtp_message(
        host=acc.host,
        port=int(acc.port or 587),
        secure=bool(acc.secure),
        username=acc.username,
        password=password,
        from_email=acc.from_email,
        from_name=acc.from_name,
        reply_to=acc.reply_to_email,
        to_email=to_email,
        subject=subject,
        text=text,
        html=html,
        in_reply_to=in_reply_to,
    )


def send_via_smtp(
    db: Session,
    bot: BusinessBot,
    *,
    to_email: str,
    subject: str,
    text: str,
    in_reply_to: Optional[str] = None,
) -> Optional[str]:
    creds = _resolve_smtp_account_creds(db, bot.organization_id)
    if not creds and not (bot.smtp_host and bot.smtp_user and bot.smtp_password):
        return None

    if creds:
        return send_with_smtp_account(
            creds["account"],
            to_email=to_email,
            subject=subject,
            text=text,
            in_reply_to=in_reply_to,
        )

    port = int(bot.smtp_port or 587)
    password = decrypt_smtp_password(bot.smtp_password)
    return _deliver_smtp_message(
        host=bot.smtp_host or "",
        port=port,
        secure=(port == 465),
        username=bot.smtp_user or "",
        password=password,
        from_email=bot.email_address or bot.smtp_user or "",
        from_name=bot.name,
        reply_to=None,
        to_email=to_email,
        subject=subject,
        text=text,
        in_reply_to=in_reply_to,
    )


def poll_imap_inbox(db: Session, bot: BusinessBot) -> List[Dict[str, Any]]:
    creds = _resolve_smtp_account_creds(db, bot.organization_id)
    candidates: List[Dict[str, Any]] = []
    if creds:
        host = (bot.imap_host or "").strip() or derive_imap_host(creds["host"], creds["from_email"])
        if host:
            own = creds["username"] if "@" in creds["username"] else (bot.email_address or creds["from_email"])
            candidates.append({"host": host, "port": bot.imap_port or 993, "user": creds["username"], "pass": creds["password"], "own": [own]})
    if bot.smtp_user and bot.smtp_password:
        host = (bot.imap_host or "").strip() or derive_imap_host(bot.smtp_host, bot.email_address or bot.smtp_user)
        if host:
            try:
                bot_pwd = decrypt_smtp_password(bot.smtp_password)
                own = bot.smtp_user if "@" in bot.smtp_user else (bot.email_address or "")
                candidates.append({"host": host, "port": bot.imap_port or 993, "user": bot.smtp_user, "pass": bot_pwd, "own": [own]})
            except Exception:
                pass

    for cand in candidates:
        results: List[Dict[str, Any]] = []
        imap = None
        try:
            imap = imaplib.IMAP4_SSL(cand["host"], cand["port"], timeout=20)
            imap.login(cand["user"], cand["pass"])
            imap.select("INBOX", readonly=True)
            typ, uidnext_data = imap.status("INBOX", "(UIDNEXT)")
            max_uid = 0
            if typ == "OK" and uidnext_data and uidnext_data[0]:
                m = re.search(rb"UIDNEXT\s+(\d+)", uidnext_data[0])
                if m:
                    max_uid = int(m.group(1)) - 1

            last_uid = bot.imap_last_uid or 0
            if last_uid > max_uid > 0:
                last_uid = 0

            if last_uid > 0:
                _, data = imap.uid("search", None, f"UID {last_uid + 1}:*")
                uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid]
            else:
                since_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%d-%b-%Y")
                _, data = imap.uid("search", None, f'(UNSEEN SINCE "{since_str}")')
                uids = [int(u) for u in (data[0] or b"").split()][-15:]

            for uid in uids:
                _, msg_data = imap.uid("fetch", str(uid), "(RFC822)")
                if not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                parsed = std_email.message_from_bytes(msg_data[0][1])
                from_name, from_addr = parseaddr(parsed.get("From") or "")
                skip = is_automated_or_self_email(from_addr, cand["own"], parsed)
                if skip:
                    continue

                body_text = ""
                html_text = ""
                if parsed.is_multipart():
                    for part in parsed.walk():
                        ctype = part.get_content_type()
                        if ctype == "text/plain" and not body_text:
                            payload = part.get_payload(decode=True) or b""
                            body_text = payload.decode(part.get_content_charset() or "utf-8", errors="replace").strip()
                        elif ctype == "text/html" and not html_text:
                            payload = part.get_payload(decode=True) or b""
                            html_text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                else:
                    payload = parsed.get_payload(decode=True) or b""
                    decoded = payload.decode(parsed.get_content_charset() or "utf-8", errors="replace")
                    if parsed.get_content_type() == "text/html":
                        html_text = decoded
                    else:
                        body_text = decoded.strip()

                raw_subj = parsed.get("Subject") or "(no subject)"
                decoded_subj_parts = []
                for part_bytes, enc in decode_header(raw_subj):
                    if isinstance(part_bytes, bytes):
                        decoded_subj_parts.append(part_bytes.decode(enc or "utf-8", errors="replace"))
                    else:
                        decoded_subj_parts.append(str(part_bytes))
                clean_subj = "".join(decoded_subj_parts).strip() or "(no subject)"

                final_text = body_text or (strip_html(html_text) if html_text else "") or "(no readable content)"
                results.append(
                    {
                        "external_id": parsed.get("Message-ID") or f"imap-{bot.id}-{uid}",
                        "thread_id": (parsed.get("References") or "").split()[0] if parsed.get("References") else parsed.get("In-Reply-To"),
                        "from_email": from_addr,
                        "from_name": from_name or None,
                        "subject": clean_subj,
                        "text": final_text,
                    }
                )

            if max_uid > 0:
                bot.imap_last_uid = max_uid
            bot.last_email_sync_at = datetime.now(timezone.utc)
            db.commit()
            imap.logout()
            return results
        except Exception:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass
    return []
