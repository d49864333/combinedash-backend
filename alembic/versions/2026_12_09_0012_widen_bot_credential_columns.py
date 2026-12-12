"""Widen business_bots credential columns to TEXT to match SQLAlchemy models.

Revision ID: 2026_12_09_0012
Revises: 2026_11_25_0011
Create Date: 2026-12-09
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "2026_12_09_0012"
down_revision: Union[str, None] = "2026_11_25_0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "business_bots",
        "whatsapp_access_token",
        existing_type=sa.String(length=512),
        type_=sa.Text(),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "telegram_bot_token",
        existing_type=sa.String(length=255),
        type_=sa.Text(),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "smtp_password",
        existing_type=sa.String(length=255),
        type_=sa.Text(),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "gmail_refresh_token",
        existing_type=sa.String(length=1024),
        type_=sa.Text(),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "business_bots",
        "gmail_refresh_token",
        existing_type=sa.Text(),
        type_=sa.String(length=1024),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "smtp_password",
        existing_type=sa.Text(),
        type_=sa.String(length=255),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "telegram_bot_token",
        existing_type=sa.Text(),
        type_=sa.String(length=255),
        existing_nullable=True,
    )
    op.alter_column(
        "business_bots",
        "whatsapp_access_token",
        existing_type=sa.Text(),
        type_=sa.String(length=512),
        existing_nullable=True,
    )
