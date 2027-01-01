import pytest
from datetime import date
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient

from app.services.longitudinal.date_range import get_date_range
from app.services.ai_context.router import HealthContextRouter

def test_date_range():
    target = date(2026, 8, 27)
    start, end = get_date_range(target, "30d")
    assert end == target
    assert start == date(2026, 7, 29)
    assert (end - start).days + 1 == 30

def test_context_router_scopes():
    # Should detect ENERGY and SYMPTOMS
    scopes = HealthContextRouter.determine_scopes("Why am I so tired and have a headache?")
    assert "ENERGY" in scopes
    assert "SYMPTOMS" in scopes
    assert "LONGITUDINAL" in scopes
    assert "NUTRITION" not in scopes

    # Should detect NUTRITION
    scopes2 = HealthContextRouter.determine_scopes("How many calories in an apple?")
    assert "NUTRITION" in scopes2
    assert "ENERGY" not in scopes2

    # General question should have no scopes
    scopes3 = HealthContextRouter.determine_scopes("Who is the prime minister of India?")
    assert len(scopes3) == 0

def test_ai_privacy_bounds(db):
    from app.services.ai_context.context_builder import HealthContextBuilder
    from app.models.health_profile import HealthProfile
    from datetime import date
    db.add(HealthProfile(id="private", user_id="private", date_of_birth=date(2000, 1, 1),
                         ai_health_personalization_enabled=False))
    db.commit()
    assert not HealthContextBuilder(db, "private").build_context(["PROFILE"])
