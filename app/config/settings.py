from pathlib import Path
from typing import List
from urllib.parse import quote_plus

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = BACKEND_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    NODE_ENV: str = "development"
    PORT: int = 8000
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    FRONTEND_URL: str = "http://localhost:3000"
    CLIENT_URL: str = "http://localhost:3000"
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    # MySQL
    DATABASE_URL: str = Field(
        default="",
        validation_alias=AliasChoices("DATABASE_URL", "MYSQL_URL"),
    )
    DB_HOST: str = Field(default="localhost", validation_alias=AliasChoices("MYSQLHOST", "DB_HOST"))
    DB_PORT: int = Field(default=3306, validation_alias=AliasChoices("MYSQLPORT", "DB_PORT"))
    DB_USER: str = Field(default="root", validation_alias=AliasChoices("MYSQLUSER", "DB_USER"))
    DB_PASSWORD: str = Field(default="", validation_alias=AliasChoices("MYSQLPASSWORD", "DB_PASSWORD"))
    DB_NAME: str = Field(
        default="aminoid_unified_db",
        validation_alias=AliasChoices("MYSQLDATABASE", "DB_NAME"),
    )
    DB_POOL_MAX: int = 10

    # JWT
    JWT_SECRET: str = "dev_secret_change_me"
    JWT_REFRESH_SECRET: str = "dev_refresh_secret_change_me"
    AMINOID_JWT_SECRET: str = ""
    AMINOID_JWT_REFRESH_SECRET: str = ""
    JWT_EXPIRES_IN: str = "15m"
    JWT_REFRESH_EXPIRES_IN: str = "7d"
    SEED_SUPERADMIN_NAME: str = "Platform Admin"
    SEED_SUPERADMIN_EMAIL: str = ""
    SEED_SUPERADMIN_PASSWORD: str = ""

    # Redis
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: str = ""

    # Qdrant & Gemini
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str = ""
    QDRANT_COLLECTION: str = "kb_chunks_gemini"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_TEXT_MODEL: str = "gemini-3.5-flash"
    GEMINI_FALLBACK_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-001"
    GEMINI_IMAGE_MODEL: str = "imagen-3.0-generate-002"
    GEMINI_VIDEO_MODEL: str = "veo-3.1-fast-generate-preview"
    EMBEDDING_DIMENSION: int = 768
    RAG_ENABLED: bool = True
    RAG_SIMILARITY_THRESHOLD: float = 0.25
    RAG_TOP_K: int = 4

    # Channels & OAuth
    TELEGRAM_WEBHOOK_SECRET: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "aminoid_verify_token"
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_API_VERSION: str = "v25.0"
    WHATSAPP_GRAPH_API_VERSION: str = "v25.0"
    EMAIL_POLL_INTERVAL_MINUTES: int = 2
    EMAIL_CREDENTIALS_ENCRYPTION_KEY: str = ""
    GMAIL_CLIENT_ID: str = ""
    GMAIL_CLIENT_SECRET: str = ""
    GMAIL_REDIRECT_URI: str = ""

    # SMM & Meta / Google / Storage
    TOKEN_ENCRYPTION_KEY: str = ""
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""
    META_GRAPH_VERSION: str = "v23.0"
    META_REDIRECT_URI: str = "http://localhost:8000/api/smm/social/facebook/callback"
    YOUTUBE_CLIENT_ID: str = ""
    YOUTUBE_CLIENT_SECRET: str = ""
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""

    @property
    def jwt_secret(self) -> str:
        return self.AMINOID_JWT_SECRET or self.JWT_SECRET

    @property
    def jwt_refresh_secret(self) -> str:
        return self.AMINOID_JWT_REFRESH_SECRET or self.JWT_REFRESH_SECRET

    @property
    def token_encryption_key(self) -> str:
        return self.TOKEN_ENCRYPTION_KEY or self.jwt_secret

    @property
    def email_encryption_key(self) -> str:
        return self.EMAIL_CREDENTIALS_ENCRYPTION_KEY or self.JWT_SECRET

    @property
    def whatsapp_api_version(self) -> str:
        return (self.WHATSAPP_API_VERSION or self.WHATSAPP_GRAPH_API_VERSION or "v25.0").strip()

    @property
    def whatsapp_app_secret(self) -> str:
        return (self.WHATSAPP_APP_SECRET or self.META_APP_SECRET or "").strip()

    @property
    def sqlalchemy_database_uri(self) -> str:
        if self.DATABASE_URL:
            uri = self.DATABASE_URL.strip()
            if uri.startswith("mysql://"):
                return uri.replace("mysql://", "mysql+pymysql://", 1)
            if not uri.startswith("mysql+pymysql://"):
                raise ValueError("DATABASE_URL must use MySQL (mysql:// or mysql+pymysql://)")
            return uri

        user = quote_plus(self.DB_USER)
        password = quote_plus(self.DB_PASSWORD)
        database = quote_plus(self.DB_NAME)
        return (
            f"mysql+pymysql://{user}:{password}@{self.DB_HOST}:{self.DB_PORT}/"
            f"{database}?charset=utf8mb4"
        )

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
