from datetime import datetime, timezone
from sqlalchemy import BigInteger, Boolean, Column, Date, DateTime, Float, Integer, JSON, String, Text
from app.database.session import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SmmUser(Base):
    __tablename__ = "smm_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, unique=True)
    hashed_password = Column(String(255), nullable=False)
    full_name = Column(String(255), nullable=True)
    avatar_url = Column(String(512), nullable=True)
    role = Column(String(50), nullable=False, default="admin")
    is_active = Column(Boolean, nullable=False, default=True)
    is_verified = Column(Boolean, nullable=False, default=True)
    organization_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmOrganization(Base):
    __tablename__ = "smm_organizations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    slug = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    logo_url = Column(String(512), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    settings = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmUserOrganization(Base):
    __tablename__ = "smm_user_organizations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False)
    organization_id = Column(Integer, nullable=False)
    role = Column(String(50), nullable=False, default="admin")
    is_default = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class BrandProfile(Base):
    __tablename__ = "brand_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    industry = Column(String(100), nullable=True)
    tagline = Column(String(255), nullable=True)
    location = Column(String(255), nullable=True)
    timings = Column(String(255), nullable=True)
    logo_url = Column(Text, nullable=True)
    tone_of_voice = Column(String(100), nullable=True)
    target_audience = Column(Text, nullable=True)
    brand_guidelines = Column(Text, nullable=True)
    cta = Column(Text, nullable=True)
    avoid = Column(Text, nullable=True)
    key_themes = Column(JSON, nullable=True)
    hashtags = Column(JSON, nullable=True)
    color_palette = Column(JSON, nullable=True)
    meta_info = Column(JSON, nullable=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmCampaign(Base):
    __tablename__ = "smm_campaigns"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(255), nullable=False)
    objective = Column(Text, nullable=True)
    start_date = Column(DateTime, nullable=True)
    end_date = Column(DateTime, nullable=True)
    tags = Column(JSON, nullable=True)
    status = Column(String(50), nullable=False, default="draft")
    organization_id = Column(Integer, nullable=False)
    brand_profile_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Content(Base):
    __tablename__ = "contents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(255), nullable=False)
    caption = Column(Text, nullable=True)
    hashtags = Column(JSON, nullable=True)
    target_platforms = Column(JSON, nullable=True)
    status = Column(String(50), nullable=False, default="draft")
    meta_info = Column(JSON, nullable=False, default=dict)
    brand_profile_id = Column(Integer, nullable=False)
    campaign_id = Column(Integer, nullable=True)
    creator_id = Column(Integer, nullable=True)
    media_asset_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    sha256_hash = Column(String(64), nullable=True)
    validation_status = Column(String(32), nullable=False, default="PENDING")
    quality_score = Column(Float, nullable=False, default=100.0)
    is_duplicate = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class MediaAsset(Base):
    __tablename__ = "media_assets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    file_name = Column(String(255), nullable=False)
    file_url = Column(String(1024), nullable=False)
    file_size_bytes = Column(BigInteger, nullable=True)
    mime_type = Column(String(100), nullable=True)
    media_type = Column(String(32), nullable=True)
    meta_info = Column(JSON, nullable=True)
    title = Column(String(255), nullable=True)
    description = Column(String(1000), nullable=True)
    alt_text = Column(String(500), nullable=True)
    tags = Column(JSON, nullable=True)
    organization_id = Column(Integer, nullable=False)
    public_id = Column(String(255), nullable=True)
    user_id = Column(Integer, nullable=True)
    sha256_hash = Column(String(64), nullable=True)
    perceptual_hash = Column(String(64), nullable=True)
    validation_status = Column(String(32), nullable=True)
    quality_score = Column(Float, nullable=True)
    is_duplicate = Column(Boolean, nullable=True, default=False)
    duplicate_of_id = Column(Integer, nullable=True)
    category_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class MediaCategory(Base):
    __tablename__ = "media_categories"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    color = Column(String(20), nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Collection(Base):
    __tablename__ = "collections"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    cover_asset_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class CollectionMedia(Base):
    __tablename__ = "collection_media"

    collection_id = Column(Integer, primary_key=True)
    media_asset_id = Column(Integer, primary_key=True)
    added_at = Column(DateTime, default=_now)


class Approval(Base):
    __tablename__ = "approvals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    status = Column(String(32), nullable=False, default="pending")
    comment = Column(Text, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    content_id = Column(Integer, nullable=False)
    requester_id = Column(Integer, nullable=True)
    reviewer_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class QualityReport(Base):
    __tablename__ = "quality_reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    asset_type = Column(String(32), nullable=False)
    media_asset_id = Column(Integer, nullable=True)
    content_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    brand_profile_id = Column(Integer, nullable=True)
    decision = Column(String(32), nullable=False)
    quality_score = Column(Float, nullable=True)
    technical_score = Column(Float, nullable=True)
    brand_score = Column(Float, nullable=True)
    content_accuracy_score = Column(Float, nullable=True)
    duplicate_status = Column(String(32), nullable=True)
    similarity_score = Column(Float, nullable=True)
    matching_asset_id = Column(Integer, nullable=True)
    matching_content_id = Column(Integer, nullable=True)
    failed_checks = Column(JSON, nullable=True)
    issues = Column(JSON, nullable=True)
    suggestions = Column(JSON, nullable=True)
    match_details = Column(JSON, nullable=True)
    metrics = Column(JSON, nullable=True)
    retry_count = Column(Integer, nullable=True, default=0)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class GenerationJob(Base):
    __tablename__ = "generation_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_type = Column(String(50), nullable=False)
    status = Column(String(32), nullable=False, default="completed")
    prompt = Column(Text, nullable=True)
    model_name = Column(String(100), nullable=True)
    parameters = Column(JSON, nullable=True)
    result_data = Column(JSON, nullable=True)
    error_message = Column(Text, nullable=True)
    tokens_used = Column(Integer, nullable=True)
    user_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class ScheduledPost(Base):
    __tablename__ = "scheduled_posts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scheduled_time = Column(DateTime, nullable=False)
    published_time = Column(DateTime, nullable=True)
    status = Column(String(50), nullable=False, default="scheduled")
    timezone = Column(String(50), nullable=True, default="UTC")
    platform_post_id = Column(String(255), nullable=True)
    publish_metadata = Column(JSON, nullable=True)
    content_id = Column(Integer, nullable=True)
    social_account_id = Column(Integer, nullable=False)
    title = Column(String(255), nullable=True)
    caption = Column(Text, nullable=True)
    hashtags = Column(JSON, nullable=True)
    internal_tags = Column(JSON, nullable=True)
    platform = Column(String(50), nullable=False)
    post_format = Column(String(50), nullable=True, default="feed")
    error_message = Column(Text, nullable=True)
    media_asset_id = Column(Integer, nullable=True)
    schedule_rule_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class PublishAttempt(Base):
    __tablename__ = "publish_attempts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    attempt_number = Column(Integer, nullable=False, default=1)
    status = Column(String(32), nullable=False)
    response_payload = Column(JSON, nullable=True)
    error_message = Column(Text, nullable=True)
    scheduled_post_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class BusinessSchedule(Base):
    __tablename__ = "business_schedules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_profile_id = Column(Integer, nullable=False)
    generation_time = Column(String(10), nullable=True)
    posting_time = Column(String(10), nullable=True)
    timezone = Column(String(50), nullable=True, default="UTC")
    auto_approve = Column(Boolean, nullable=False, default=True)
    is_active = Column(Boolean, nullable=False, default=True)
    target_platforms = Column(JSON, nullable=True)
    notification_settings = Column(JSON, nullable=True)
    organization_id = Column(Integer, nullable=False)
    generation_date = Column(String(10), nullable=True)
    posting_date = Column(String(10), nullable=True)
    auto_schedule = Column(Boolean, nullable=False, default=True)
    selected_social_account_ids = Column(JSON, nullable=True)
    image_count = Column(Integer, nullable=True, default=1)
    video_count = Column(Integer, nullable=True, default=0)
    cadence_days = Column(Integer, nullable=True, default=1)
    content_type = Column(String(20), nullable=True, default="image")
    content_preferences = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brand_profile_id = Column(Integer, nullable=False)
    run_date = Column(Date, nullable=False)
    status = Column(String(30), nullable=False, default="pending")
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    error = Column(Text, nullable=True)
    quality_score = Column(Float, nullable=True)
    stats = Column(JSON, nullable=True)
    organization_id = Column(Integer, nullable=False)
    stage = Column(String(50), nullable=True)
    progress_percent = Column(Integer, nullable=True, default=0)
    attempts = Column(Integer, nullable=True, default=0)
    lease_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class AutonomousPost(Base):
    __tablename__ = "autonomous_posts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    brief_id = Column(Integer, nullable=True)
    brand_profile_id = Column(Integer, nullable=False)
    status = Column(String(30), nullable=False, default="draft")
    scheduled_time = Column(DateTime, nullable=True)
    quality_report = Column(JSON, nullable=True)
    auto_approved = Column(Boolean, nullable=True, default=False)
    rejection_reason = Column(Text, nullable=True)
    editor_notes = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Analytics(Base):
    __tablename__ = "analytics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(Date, nullable=False)
    impressions = Column(BigInteger, nullable=False, default=0)
    reach = Column(BigInteger, nullable=False, default=0)
    engagements = Column(BigInteger, nullable=False, default=0)
    likes = Column(Integer, nullable=False, default=0)
    comments = Column(Integer, nullable=False, default=0)
    shares = Column(Integer, nullable=False, default=0)
    clicks = Column(Integer, nullable=False, default=0)
    engagement_rate = Column(Float, nullable=False, default=0.0)
    raw_metrics = Column(JSON, nullable=True)
    social_account_id = Column(Integer, nullable=False)
    views = Column(BigInteger, nullable=False, default=0)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SocialAccount(Base):
    __tablename__ = "social_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    platform = Column(String(50), nullable=False)
    account_name = Column(String(255), nullable=False)
    account_id = Column(String(255), nullable=False)
    profile_url = Column(String(512), nullable=True)
    access_token = Column(String(1024), nullable=False)
    refresh_token = Column(String(1024), nullable=True)
    token_expires_at = Column(DateTime, nullable=True)
    is_connected = Column(Boolean, nullable=False, default=True)
    meta_info = Column(JSON, nullable=True)
    brand_profile_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmAuditLog(Base):
    __tablename__ = "smm_audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    action = Column(String(100), nullable=False)
    entity_type = Column(String(100), nullable=True)
    entity_id = Column(Integer, nullable=True)
    ip_address = Column(String(45), nullable=True)
    details = Column(JSON, nullable=True)
    user_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmNotification(Base):
    __tablename__ = "smm_notifications"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=True)
    event_type = Column(String(64), nullable=True)
    severity = Column(String(32), nullable=True, default="info")
    link = Column(String(255), nullable=True)
    metadata_json = Column(JSON, nullable=True)
    is_read = Column(Boolean, nullable=False, default=False)
    read_at = Column(DateTime, nullable=True)
    dedup_key = Column(String(191), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class PlatformIntegration(Base):
    __tablename__ = "platform_integrations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    platform = Column(String(50), nullable=False)
    display_name = Column(String(100), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    environment = Column(String(20), nullable=True, default="production")
    client_id = Column(String(255), nullable=True)
    client_secret_encrypted = Column(String(1024), nullable=True)
    api_key_encrypted = Column(String(1024), nullable=True)
    api_secret_encrypted = Column(String(1024), nullable=True)
    auth_url = Column(String(512), nullable=True)
    token_url = Column(String(512), nullable=True)
    api_base_url = Column(String(512), nullable=True)
    api_version = Column(String(50), nullable=True)
    redirect_uri = Column(String(512), nullable=True)
    scopes = Column(JSON, nullable=True)
    webhook_url = Column(String(512), nullable=True)
    config_notes = Column(Text, nullable=True)
    extra_settings = Column(JSON, nullable=True)
    last_tested_at = Column(DateTime, nullable=True)
    test_status = Column(String(50), nullable=True)
    test_message = Column(Text, nullable=True)
    last_updated_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SmmSubscription(Base):
    __tablename__ = "smm_subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tier = Column(String(50), nullable=False, default="free")
    status = Column(String(50), nullable=False, default="active")
    stripe_customer_id = Column(String(255), nullable=True)
    stripe_subscription_id = Column(String(255), nullable=True)
    current_period_start = Column(DateTime, nullable=True)
    current_period_end = Column(DateTime, nullable=True)
    monthly_generation_limit = Column(Integer, nullable=True)
    monthly_posts_limit = Column(Integer, nullable=True)
    organization_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)
