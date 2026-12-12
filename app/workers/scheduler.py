import logging
from datetime import datetime, timedelta, timezone
from apscheduler.schedulers.background import BackgroundScheduler

logger = logging.getLogger("aminoid.scheduler")
from app.config.settings import settings
from app.database.session import SessionLocal
from app.models.core_ar import BusinessBot, Campaign, Ticket
from app.models.smm import ScheduledPost
from app.modules.auto_resolution.services.conversation_service import ingest_channel_message
from app.modules.auto_resolution.services.email_service import poll_imap_inbox
from app.modules.social_media.services.publishing_service import publish_scheduled_post

_scheduler: BackgroundScheduler | None = None
_email_polling = False


def poll_all_inboxes_job() -> None:
    global _email_polling
    if _email_polling:
        return
    _email_polling = True
    db = SessionLocal()
    try:
        bots = db.query(BusinessBot).filter(BusinessBot.email_enabled == True, BusinessBot.is_active == True).all()
        for bot in bots:
            try:
                emails = poll_imap_inbox(db, bot)
                for em in emails:
                    ingest_channel_message(
                        db,
                        organization_id=bot.organization_id,
                        bot_id=bot.id,
                        channel="email",
                        channel_user_id=em["from_email"],
                        customer_name=em.get("from_name"),
                        customer_email=em["from_email"],
                        content=em["text"],
                        external_id=em["external_id"],
                        external_thread_id=em.get("thread_id") or em["external_id"],
                        subject=em.get("subject"),
                    )
            except Exception as exc:
                db.rollback()
                logger.warning("Email poll failed for bot %s: %s", bot.id, exc)
    except Exception as exc:
        db.rollback()
        logger.exception("Email poller job error: %s", exc)
    finally:
        db.close()
        _email_polling = False


def sla_monitor_job() -> None:
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        overdue = (
            db.query(Ticket)
            .filter(Ticket.status.in_(["open", "in_progress"]), Ticket.sla_due_at != None, Ticket.sla_due_at < now)
            .all()
        )
        for t in overdue:
            if t.priority != "urgent":
                t.priority = "urgent"
        if overdue:
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def ticket_auto_close_job() -> None:
    db = SessionLocal()
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        stale = (
            db.query(Ticket)
            .filter(Ticket.status == "resolved", Ticket.resolved_at != None, Ticket.resolved_at < cutoff)
            .all()
        )
        for t in stale:
            t.status = "closed"
            t.closed_at = datetime.now(timezone.utc)
        if stale:
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def campaign_runner_job() -> None:
    from app.modules.auto_resolution.routes.ar_parity_routes import execute_campaign_send

    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        due = (
            db.query(Campaign)
            .filter(Campaign.status == "scheduled", Campaign.scheduled_at != None, Campaign.scheduled_at <= now)
            .all()
        )
        for c in due:
            execute_campaign_send(db, c, retry_only=False)
    except Exception:
        db.rollback()
    finally:
        db.close()


def smm_scheduled_posts_job() -> None:
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        due = (
            db.query(ScheduledPost)
            .filter(ScheduledPost.status == "scheduled", ScheduledPost.scheduled_time <= now)
            .limit(10)
            .all()
        )
        for post in due:
            post.status = "publishing"
            db.commit()
            publish_scheduled_post(db, post)
    except Exception:
        db.rollback()
    finally:
        db.close()


def smm_analytics_sync_job() -> None:
    from app.models.smm import SmmOrganization
    from app.modules.social_media.services.analytics_service import sync_social_analytics

    db = SessionLocal()
    try:
        for org in db.query(SmmOrganization).filter(SmmOrganization.is_active == True).all():
            try:
                sync_social_analytics(db, org.id)
            except Exception:
                db.rollback()
    finally:
        db.close()


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 30}
    )
    _scheduler.add_job(
        poll_all_inboxes_job,
        "interval",
        minutes=max(1, settings.EMAIL_POLL_INTERVAL_MINUTES),
        id="ar_email_poller",
        replace_existing=True,
    )
    _scheduler.add_job(sla_monitor_job, "interval", minutes=5, id="ar_sla_monitor", replace_existing=True)
    _scheduler.add_job(ticket_auto_close_job, "interval", minutes=60, id="ar_ticket_auto_close", replace_existing=True)
    _scheduler.add_job(campaign_runner_job, "interval", minutes=1, id="ar_campaign_runner", replace_existing=True)
    _scheduler.add_job(smm_scheduled_posts_job, "interval", minutes=1, id="smm_scheduled_posts", replace_existing=True)
    _scheduler.add_job(smm_analytics_sync_job, "interval", minutes=15, id="smm_analytics_sync", replace_existing=True)
    _scheduler.start()


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
