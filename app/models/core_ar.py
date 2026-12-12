import uuid
from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, JSON, Numeric, String, Text
from sqlalchemy.orm import relationship
from app.database.session import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Organization(Base):
    __tablename__ = "organizations"

    id = Column(String(36), primary_key=True, default=_uuid)
    name = Column(String(255), nullable=False)
    slug = Column(String(255), nullable=False, unique=True)
    owner_email = Column(String(255), nullable=False)
    plan = Column(String(50), nullable=False, default="free")
    is_active = Column(Boolean, nullable=False, default=True)
    timezone = Column(String(100), nullable=False, default="UTC")
    business_hours_start = Column(String(10), nullable=False, default="09:00")
    business_hours_end = Column(String(10), nullable=False, default="18:00")
    logo_url = Column(String(500), nullable=True)
    primary_color = Column(String(20), nullable=True)
    custom_domain = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    department_id = Column(String(36), nullable=True)
    team_id = Column(String(36), nullable=True)
    custom_role_id = Column(String(36), nullable=True)
    token_version = Column(Integer, nullable=False, default=0)
    name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False, unique=True)
    password = Column(String(255), nullable=False)
    role = Column(String(50), nullable=False, default="support_agent")
    is_active = Column(Boolean, nullable=False, default=True)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


    organization = relationship("Organization")


class BusinessBot(Base):
    __tablename__ = "business_bots"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    whatsapp_phone_number_id = Column(String(255), nullable=True)
    whatsapp_access_token = Column(Text, nullable=True)
    whatsapp_enabled = Column(Boolean, nullable=False, default=False)
    whatsapp_webhook_verify_token = Column(String(255), nullable=True)
    telegram_bot_token = Column(Text, nullable=True)
    telegram_enabled = Column(Boolean, nullable=False, default=False)
    telegram_webhook_configured = Column(Boolean, nullable=False, default=False)
    email_address = Column(String(255), nullable=True)
    email_enabled = Column(Boolean, nullable=False, default=False)
    gmail_refresh_token = Column(Text, nullable=True)
    gmail_email_address = Column(String(255), nullable=True)
    gmail_history_id = Column(String(255), nullable=True)
    smtp_host = Column(String(255), nullable=True)
    smtp_port = Column(Integer, nullable=True)
    smtp_user = Column(String(255), nullable=True)
    smtp_password = Column(Text, nullable=True)
    imap_host = Column(String(255), nullable=True)
    imap_port = Column(Integer, nullable=True)
    last_email_sync_at = Column(DateTime, nullable=True)
    imap_last_uid = Column(Integer, nullable=True)
    website_widget_enabled = Column(Boolean, nullable=False, default=True)
    website_widget_greeting = Column(Text, nullable=True)
    system_prompt = Column(Text, nullable=False, default="You are a helpful AI customer support assistant.")
    ai_model = Column(String(100), nullable=False, default="gemini-3.5-flash-lite")
    ai_temperature = Column(Float, nullable=False, default=0.4)
    confidence_threshold = Column(Float, nullable=False, default=0.7)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class Customer(Base):
    __tablename__ = "customers"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=True)
    email = Column(String(255), nullable=True)
    phone = Column(String(50), nullable=True)
    channel = Column(String(50), nullable=False)
    channel_user_id = Column(String(255), nullable=False)
    metadata_json = Column("metadata", JSON, nullable=False, default=dict)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    bot_id = Column(String(36), ForeignKey("business_bots.id"), nullable=False)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=False)
    channel = Column(String(50), nullable=False)
    status = Column(String(50), nullable=False, default="open")
    assigned_agent_id = Column(String(36), nullable=True)
    last_message_at = Column(DateTime, default=_now)
    intent = Column(String(100), nullable=True)
    priority = Column(String(20), nullable=False, default="medium")
    tags = Column(JSON, nullable=False, default=list)
    external_thread_id = Column(String(255), nullable=True)
    subject = Column(String(500), nullable=True)
    follow_up_notified_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


    customer = relationship("Customer")
    bot = relationship("BusinessBot")


class Message(Base):
    __tablename__ = "messages"

    id = Column(String(36), primary_key=True, default=_uuid)
    conversation_id = Column(String(36), ForeignKey("conversations.id"), nullable=False)
    sender = Column(String(30), nullable=False)
    sender_user_id = Column(String(36), nullable=True)
    content = Column(Text, nullable=False)
    confidence_score = Column(Float, nullable=True)
    attachments = Column(JSON, nullable=False, default=list)
    external_id = Column(String(255), nullable=True)
    status = Column(String(30), nullable=False, default="sent")
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class Ticket(Base):
    __tablename__ = "tickets"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    conversation_id = Column(String(36), ForeignKey("conversations.id"), nullable=False)
    customer_id = Column(String(36), ForeignKey("customers.id"), nullable=False)
    assigned_agent_id = Column(String(36), nullable=True)
    subject = Column(String(500), nullable=False)
    description = Column(Text, nullable=True)
    department = Column(String(100), nullable=True)
    status = Column(String(50), nullable=False, default="open")
    priority = Column(String(20), nullable=False, default="medium")
    sla_due_at = Column(DateTime, nullable=True)
    sla_breached = Column(Boolean, nullable=False, default=False)
    merged_into_ticket_id = Column(String(36), nullable=True)
    is_escalated = Column(Boolean, nullable=False, default=False)
    escalated_at = Column(DateTime, nullable=True)
    escalated_by = Column(String(36), nullable=True)
    escalation_reason = Column(Text, nullable=True)
    csat_rating = Column(Integer, nullable=True)
    csat_comment = Column(Text, nullable=True)
    csat_submitted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class KnowledgeBaseDoc(Base):
    __tablename__ = "knowledge_base"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    bot_id = Column(String(36), ForeignKey("business_bots.id"), nullable=False)
    type = Column(String(50), nullable=False, default="text")
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    source_url = Column(String(500), nullable=True)
    vector_id = Column(String(255), nullable=True)
    embedding_json = Column(JSON, nullable=True)
    is_indexed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class SmtpAccount(Base):
    __tablename__ = "smtp_accounts"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(120), nullable=False)
    provider = Column(String(50), nullable=False)
    host = Column(String(255), nullable=False)
    port = Column(Integer, nullable=False)
    secure = Column(Boolean, nullable=False, default=False)
    username = Column(String(255), nullable=False)
    encrypted_password = Column(Text, nullable=False)
    from_name = Column(String(255), nullable=True)
    from_email = Column(String(255), nullable=False)
    reply_to_email = Column(String(255), nullable=True)
    bounce_email = Column(String(255), nullable=True)
    dkim_selector = Column(String(120), nullable=True)
    is_default = Column(Boolean, nullable=False, default=False)
    last_tested_at = Column(DateTime, nullable=True)
    last_test_succeeded = Column(Boolean, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class Contact(Base):
    __tablename__ = "contacts"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    first_name = Column(String(100), nullable=True)
    last_name = Column(String(100), nullable=True)
    phone = Column(String(50), nullable=True)
    email = Column(String(255), nullable=True)
    phone_valid = Column(Boolean, nullable=False, default=False)
    email_valid = Column(Boolean, nullable=False, default=False)
    custom_fields = Column(JSON, nullable=False, default=dict)
    source = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)



class Campaign(Base):
    __tablename__ = "campaigns"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    bot_id = Column(String(36), ForeignKey("business_bots.id"), nullable=False)
    contact_group_id = Column(String(36), nullable=True)
    name = Column(String(255), nullable=False)
    channel = Column(String(50), nullable=False)
    message_template = Column(Text, nullable=False)
    email_subject = Column(String(500), nullable=True)
    status = Column(String(50), nullable=False, default="draft")
    scheduled_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_by = Column(String(36), nullable=False)
    total_recipients = Column(Integer, nullable=False, default=0)
    sent_count = Column(Integer, nullable=False, default=0)
    delivered_count = Column(Integer, nullable=False, default=0)
    read_count = Column(Integer, nullable=False, default=0)
    failed_count = Column(Integer, nullable=False, default=0)
    replied_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

class Company(Base):
    __tablename__ = "companies"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    website = Column(String(255), nullable=True)
    industry = Column(String(150), nullable=True)
    phone = Column(String(32), nullable=True)
    email = Column(String(255), nullable=True)
    address = Column(String(500), nullable=True)
    city = Column(String(150), nullable=True)
    country = Column(String(150), nullable=True)
    size = Column(String(50), nullable=True)
    annual_revenue = Column(Numeric(14, 2), nullable=True)
    description = Column(Text, nullable=True)
    owner_id = Column(String(36), nullable=True)
    created_by = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Lead(Base):
    __tablename__ = "leads"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    first_name = Column(String(120), nullable=True)
    last_name = Column(String(120), nullable=True)
    email = Column(String(255), nullable=True)
    phone = Column(String(32), nullable=True)
    company_id = Column(String(36), nullable=True)
    company_name = Column(String(255), nullable=True)
    designation = Column(String(150), nullable=True)
    website = Column(String(255), nullable=True)
    status = Column(String(50), nullable=False, default="new")
    source = Column(String(50), nullable=True, default="manual")
    score = Column(Integer, nullable=True, default=0)
    priority = Column(String(50), nullable=True, default="medium")
    owner_id = Column(String(36), nullable=True)
    department_id = Column(String(36), nullable=True)
    team_id = Column(String(36), nullable=True)
    budget = Column(Numeric(14, 2), nullable=True)
    product_interest = Column(String(255), nullable=True)
    country = Column(String(150), nullable=True)
    city = Column(String(150), nullable=True)
    industry = Column(String(150), nullable=True)
    custom_fields = Column(JSON, nullable=False, default=dict)
    converted_to_opportunity_id = Column(String(36), nullable=True)
    converted_at = Column(DateTime, nullable=True)
    created_by = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Opportunity(Base):
    __tablename__ = "opportunities"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    lead_id = Column(String(36), nullable=True)
    company_id = Column(String(36), nullable=True)
    contact_id = Column(String(36), nullable=True)
    stage = Column(String(50), nullable=False, default="prospecting")
    expected_revenue = Column(Numeric(14, 2), nullable=True)
    probability = Column(Integer, nullable=True, default=10)
    close_date = Column(Date, nullable=True)
    salesperson_id = Column(String(36), nullable=True)
    description = Column(Text, nullable=True)
    won_at = Column(DateTime, nullable=True)
    lost_at = Column(DateTime, nullable=True)
    lost_reason = Column(String(500), nullable=True)
    created_by = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Appointment(Base):
    __tablename__ = "appointments"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    customer_id = Column(String(36), nullable=True)
    title = Column(String(255), nullable=False)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=False)
    provider = Column(String(50), nullable=True, default="internal")
    description = Column(Text, nullable=True)
    external_event_id = Column(String(255), nullable=True)
    status = Column(String(50), nullable=False, default="scheduled")
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Department(Base):
    __tablename__ = "departments"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(150), nullable=False)
    description = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Team(Base):
    __tablename__ = "teams"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    department_id = Column(String(36), nullable=True)
    name = Column(String(150), nullable=False)
    leader_id = Column(String(36), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Role(Base):
    __tablename__ = "roles"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    permissions = Column(JSON, nullable=True)
    is_system = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Setting(Base):
    __tablename__ = "settings"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    key = Column(String(150), nullable=False)
    value = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    id = Column(String(36), primary_key=True, default=_uuid)
    key = Column(String(150), nullable=False)
    value = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(150), nullable=False)
    key_prefix = Column(String(16), nullable=False)
    key_hash = Column(String(64), nullable=False)
    last_used_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=_now)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    user_id = Column(String(36), nullable=True)
    action = Column(String(150), nullable=False)
    entity_type = Column(String(100), nullable=True)
    entity_id = Column(String(36), nullable=True)
    metadata_ = Column("metadata", JSON, nullable=True)
    ip_address = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=_now)


class Notification(Base):
    __tablename__ = "notifications"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    user_id = Column(String(36), nullable=False)
    type = Column(String(100), nullable=False)
    title = Column(String(255), nullable=False)
    body = Column(Text, nullable=True)
    link = Column(String(1024), nullable=True)
    is_read = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)


class Workflow(Base):
    __tablename__ = "workflows"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    trigger_type = Column(String(50), nullable=False)
    conditions = Column(JSON, nullable=True)
    actions = Column(JSON, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    plan_key = Column(String(64), nullable=False)
    status = Column(String(50), nullable=False, default="active")
    current_period_start = Column(DateTime, nullable=True)
    current_period_end = Column(DateTime, nullable=True)
    cancel_at_period_end = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    subscription_id = Column(String(36), nullable=True)
    invoice_number = Column(String(40), nullable=False)
    amount_usd = Column(Numeric(10, 2), nullable=False)
    status = Column(String(50), nullable=False, default="paid")
    issued_at = Column(DateTime, nullable=True)
    due_at = Column(DateTime, nullable=True)
    paid_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class Plan(Base):
    __tablename__ = "plans"

    id = Column(String(36), primary_key=True, default=_uuid)
    key = Column(String(64), nullable=False)
    name = Column(String(150), nullable=False)
    description = Column(String(500), nullable=True)
    price_usd = Column(Numeric(10, 2), nullable=False)
    max_users = Column(Integer, nullable=True)
    max_bots = Column(Integer, nullable=True)
    max_knowledge_base_entries = Column(Integer, nullable=True)
    max_conversations_per_month = Column(Integer, nullable=True)
    is_custom = Column(Boolean, nullable=False, default=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class AiResponseLog(Base):
    __tablename__ = "ai_response_logs"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    bot_id = Column(String(36), nullable=False)
    conversation_id = Column(String(36), nullable=True)
    message_id = Column(String(36), nullable=True)
    query = Column(Text, nullable=True)
    retrieved_chunk_ids = Column(JSON, nullable=True)
    model = Column(String(100), nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    confidence_score = Column(Float, nullable=True)
    response = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_now)


class RagFeedback(Base):
    __tablename__ = "rag_feedback"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    bot_id = Column(String(36), nullable=True)
    user_id = Column(String(36), nullable=True)
    question = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    rating = Column(String(20), nullable=False)
    corrected_answer = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="pending")
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class ContactGroup(Base):
    __tablename__ = "contact_groups"

    id = Column(String(36), primary_key=True, default=_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(150), nullable=False)
    description = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class ContactGroupMember(Base):
    __tablename__ = "contact_group_members"

    id = Column(String(36), primary_key=True, default=_uuid)
    contact_id = Column(String(36), ForeignKey("contacts.id"), nullable=False)
    contact_group_id = Column(String(36), ForeignKey("contact_groups.id"), nullable=False)
    created_at = Column(DateTime, default=_now)


class CampaignRecipient(Base):
    __tablename__ = "campaign_recipients"

    id = Column(String(36), primary_key=True, default=_uuid)
    campaign_id = Column(String(36), ForeignKey("campaigns.id"), nullable=False)
    contact_id = Column(String(36), ForeignKey("contacts.id"), nullable=False)
    external_message_id = Column(String(255), nullable=True)
    status = Column(String(32), nullable=False, default="pending")
    error_message = Column(String(500), nullable=True)
    retry_count = Column(Integer, nullable=False, default=0)
    sent_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    read_at = Column(DateTime, nullable=True)
    replied_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)
