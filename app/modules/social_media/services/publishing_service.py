import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.security import decrypt_token, encrypt_token
from app.models.smm import MediaAsset, PublishAttempt, ScheduledPost, SmmNotification, SocialAccount


def _graph_base() -> str:
    ver = (settings.META_GRAPH_VERSION or "v23.0").strip()
    return f"https://graph.facebook.com/{ver}"


MEDIA_SERVE_DIR = Path(__file__).resolve().parents[4] / "uploads" / "smm_prepared"


def resolve_public_media_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    url = raw_url.strip()
    base = (settings.PUBLIC_BASE_URL or "").rstrip("/")
    if url.startswith("/"):
        return f"{base}{url}" if base else url
    if ("localhost" in url or "127.0.0.1" in url) and base:
        idx = url.find("/uploads")
        if idx != -1:
            return f"{base}{url[idx:]}"
    return url


def prepare_instagram_image(local_path: str) -> Optional[str]:
    """Normalize local image to JPEG within Instagram's [0.8, 1.91] aspect ratio."""
    try:
        MEDIA_SERVE_DIR.mkdir(parents=True, exist_ok=True)
        with Image.open(local_path) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            ratio = w / max(1, h)
            if ratio < 0.8:
                target_w = int(h * 0.8)
                canvas = Image.new("RGB", (target_w, h), (255, 255, 255))
                canvas.paste(rgb, ((target_w - w) // 2, 0))
                rgb = canvas
            elif ratio > 1.91:
                target_h = int(w / 1.91)
                canvas = Image.new("RGB", (w, target_h), (255, 255, 255))
                canvas.paste(rgb, (0, (target_h - h) // 2))
                rgb = canvas
            out_name = f"ig_{uuid.uuid4().hex[:12]}.jpg"
            out_path = MEDIA_SERVE_DIR / out_name
            rgb.save(out_path, format="JPEG", quality=92)
            base = (settings.PUBLIC_BASE_URL or "").rstrip("/")
            return f"{base}/uploads/smm_prepared/{out_name}" if base else str(out_path)
    except Exception:
        return None


def _compose_caption(post: ScheduledPost) -> str:
    caption = (post.caption or "").strip()
    tags = post.hashtags or []
    if isinstance(tags, list) and tags:
        tag_str = " ".join(t if str(t).startswith("#") else f"#{t}" for t in tags if t)
        if tag_str and tag_str not in caption:
            caption = f"{caption}\n\n{tag_str}".strip()
    return caption


def publish_scheduled_post(db: Session, post: ScheduledPost) -> dict[str, Any]:
    account = db.query(SocialAccount).filter(SocialAccount.id == post.social_account_id).first()
    if not account or not account.is_connected:
        post.status = "failed"
        post.error_message = "Social account not connected"
        db.commit()
        return {"ok": False, "error": post.error_message}

    token = decrypt_token(account.access_token)
    if not token:
        post.status = "failed"
        post.error_message = "Failed to decrypt social account access token"
        db.commit()
        return {"ok": False, "error": post.error_message}

    media_url = ""
    media_type = "image"
    if post.media_asset_id:
        asset = db.query(MediaAsset).filter(MediaAsset.id == post.media_asset_id).first()
        if asset:
            media_url = resolve_public_media_url(asset.file_url)
            local_root = Path(__file__).resolve().parents[4]
            local_rel = asset.file_url.lstrip("/") if asset.file_url else ""
            local_file = (local_root / local_rel) if local_rel else None
            if asset.media_type and "video" in asset.media_type.lower():
                media_type = "video"
            elif post.platform.lower() == "instagram" and local_file and local_file.exists():
                prepared = prepare_instagram_image(str(local_file))
                if prepared:
                    media_url = prepared

    caption = _compose_caption(post)
    platform = post.platform.lower()
    attempt_num = (
        db.query(PublishAttempt).filter(PublishAttempt.scheduled_post_id == post.id).count() + 1
    )

    try:
        result: dict[str, Any] = {}
        with httpx.Client(timeout=40.0) as client:
            if platform == "instagram":
                if not media_url or not media_url.startswith("https://"):
                    raise ValueError(
                        "Instagram publishing requires a publicly accessible HTTPS media URL (configure PUBLIC_BASE_URL or Cloudinary)."
                    )
                create_payload: dict[str, Any] = {"caption": caption, "access_token": token}
                if media_type == "video":
                    create_payload["media_type"] = "REELS"
                    create_payload["video_url"] = media_url
                else:
                    create_payload["image_url"] = media_url

                c_resp = client.post(f"{_graph_base()}/{account.account_id}/media", data=create_payload)
                c_data = c_resp.json()
                if c_resp.status_code >= 400 or "id" not in c_data:
                    raise ValueError(c_data.get("error", {}).get("message", str(c_data)))
                creation_id = c_data["id"]

                for _ in range(15):
                    st_resp = client.get(
                        f"{_graph_base()}/{creation_id}",
                        params={"fields": "status_code", "access_token": token},
                    )
                    st = st_resp.json().get("status_code")
                    if st == "FINISHED":
                        break
                    if st == "ERROR":
                        raise ValueError("Instagram media container processing failed")
                    time.sleep(2)

                p_resp = client.post(
                    f"{_graph_base()}/{account.account_id}/media_publish",
                    data={"creation_id": creation_id, "access_token": token},
                )
                result = p_resp.json()
                if p_resp.status_code >= 400 or "id" not in result:
                    raise ValueError(result.get("error", {}).get("message", str(result)))

            elif platform == "facebook":
                if media_url and media_url.startswith("http") and media_type == "video":
                    resp = client.post(
                        f"{_graph_base()}/{account.account_id}/videos",
                        data={"file_url": media_url, "description": caption, "access_token": token},
                        timeout=120.0,
                    )
                elif media_url and media_url.startswith("http"):
                    resp = client.post(
                        f"{_graph_base()}/{account.account_id}/photos",
                        data={"url": media_url, "caption": caption, "access_token": token},
                    )
                else:
                    resp = client.post(
                        f"{_graph_base()}/{account.account_id}/feed",
                        data={"message": caption, "access_token": token},
                    )
                result = resp.json()
                if resp.status_code >= 400 or "id" not in result:
                    raise ValueError(result.get("error", {}).get("message", str(result)))

            elif platform == "youtube":
                # Refresh OAuth token if refresh_token is available
                yt_token = token
                if account.refresh_token:
                    rt = decrypt_token(account.refresh_token)
                    cid = settings.YOUTUBE_CLIENT_ID or settings.GOOGLE_CLIENT_ID
                    csec = settings.YOUTUBE_CLIENT_SECRET or settings.GOOGLE_CLIENT_SECRET
                    if rt and cid and csec:
                        tr = client.post(
                            "https://oauth2.googleapis.com/token",
                            data={
                                "client_id": cid,
                                "client_secret": csec,
                                "refresh_token": rt,
                                "grant_type": "refresh_token",
                            },
                        )
                        if tr.status_code == 200 and tr.json().get("access_token"):
                            yt_token = tr.json()["access_token"]
                            account.access_token = encrypt_token(yt_token)

                if not post.media_asset_id:
                    raise ValueError("YouTube publishing requires a video media asset.")
                asset = db.query(MediaAsset).filter(MediaAsset.id == post.media_asset_id).first()
                if not asset or (asset.media_type and "video" not in asset.media_type.lower()):
                    raise ValueError("YouTube publishing requires a video file (image-only posts are not supported).")

                # Load video bytes from local path or public URL
                video_bytes: bytes
                local_rel = asset.file_url.lstrip("/")
                local_candidate = Path(__file__).resolve().parents[4] / local_rel
                if local_candidate.exists():
                    video_bytes = local_candidate.read_bytes()
                elif media_url.startswith("http"):
                    vr = client.get(media_url, timeout=60.0)
                    if vr.status_code >= 400:
                        raise ValueError(f"Failed to download video from {media_url} (HTTP {vr.status_code})")
                    video_bytes = vr.content
                else:
                    raise ValueError(f"Video file not found for YouTube upload: {asset.file_url}")

                tags = [str(t).lstrip("#") for t in (post.hashtags or []) if t][:30]
                meta_payload = {
                    "snippet": {
                        "title": (post.title or caption or "Untitled Video")[:100],
                        "description": caption[:5000],
                        "tags": tags,
                    },
                    "status": {"privacyStatus": (post.publish_metadata or {}).get("privacyStatus", "public") if isinstance(post.publish_metadata, dict) else "public"},
                }
                init_resp = client.post(
                    "https://www.googleapis.com/upload/youtube/v3/videos",
                    params={"uploadType": "resumable", "part": "snippet,status"},
                    headers={
                        "Authorization": f"Bearer {yt_token}",
                        "Content-Type": "application/json; charset=UTF-8",
                        "X-Upload-Content-Length": str(len(video_bytes)),
                        "X-Upload-Content-Type": asset.mime_type or "video/mp4",
                    },
                    json=meta_payload,
                )
                if init_resp.status_code >= 400 or "location" not in init_resp.headers:
                    raise ValueError(f"YouTube upload init failed (HTTP {init_resp.status_code}): {init_resp.text[:300]}")
                upload_url = init_resp.headers["location"]
                up_resp = client.put(
                    upload_url,
                    headers={"Content-Type": asset.mime_type or "video/mp4"},
                    content=video_bytes,
                    timeout=180.0,
                )
                result = up_resp.json()
                if up_resp.status_code >= 400 or "id" not in result:
                    raise ValueError(f"YouTube video upload failed (HTTP {up_resp.status_code}): {up_resp.text[:300]}")

            else:
                raise ValueError(f"Unsupported platform: {platform}")

        post.status = "published"
        post.published_time = datetime.now(timezone.utc)
        post.platform_post_id = str(result.get("id", ""))
        post.publish_metadata = result
        post.error_message = None

        db.add(
            PublishAttempt(
                scheduled_post_id=post.id,
                attempt_number=attempt_num,
                status="success",
                response_payload=result,
            )
        )
        db.add(
            SmmNotification(
                organization_id=post.organization_id,
                user_id=post.user_id,
                title=f"Published to {platform.title()}",
                message=f"Post '{post.title or post.id}' was published successfully.",
                event_type="post_published",
                severity="success",
            )
        )
        db.commit()
        return {"ok": True, "platformPostId": post.platform_post_id, "data": result}

    except Exception as exc:
        err_msg = str(exc)
        post.status = "failed"
        post.error_message = err_msg
        db.add(
            PublishAttempt(
                scheduled_post_id=post.id,
                attempt_number=attempt_num,
                status="failed",
                error_message=err_msg,
            )
        )
        db.commit()
        return {"ok": False, "error": err_msg}
