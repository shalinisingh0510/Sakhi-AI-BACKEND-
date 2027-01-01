from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class JournalEntry(Base):
    __tablename__ = "health_journal"
    profile_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("health_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class PartnerAccess(Base):
    __tablename__ = "health_partner_access"
    owner: Mapped[str] = mapped_column(
        String(36), ForeignKey("health_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    partner: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("health_profiles.id", ondelete="CASCADE"), unique=True
    )
    digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
