from datetime import date, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.models.menstrual_cycle import PeriodLog
from app.models.symptom_log import SymptomLog
from app.repositories.cycle import PeriodLogRepository
from app.services.ai import AIService
from app.services.ai_orchestration.safety import HealthSafetyRouter, SafetyRiskLevel
from app.services.longitudinal.pattern_engine import SymptomPatternEngine


@pytest.mark.parametrize("text,level", [
    ("I can't breathe", SafetyRiskLevel.URGENT_EMERGENCY),
    ("Do I have cancer?", SafetyRiskLevel.HIGH_RISK_MEDICAL),
    ("I have severe pain after football", SafetyRiskLevel.URGENT_EMERGENCY),
    ("मुझे सांस नहीं आ रही", SafetyRiskLevel.URGENT_EMERGENCY),
    ("क्या मुझे कैंसर है?", SafetyRiskLevel.HIGH_RISK_MEDICAL),
])
def test_safety_before_generation(text, level):
    result = HealthSafetyRouter().validate_pre_generation(text)
    assert not result.is_safe and result.risk_level == level and result.fallback_message
    provider = Mock()
    service = AIService(Mock(), Mock(), provider)
    for context in [None, {"records": [], "age": 25}]:
        reply = service._generate_orchestrated_reply(text, "Test", "english", [], health_context=context)
        assert reply.answer == result.fallback_message
    assert not provider.mock_calls


def test_diet_is_not_an_emergency():
    assert HealthSafetyRouter().validate_pre_generation("How can I balance my diet?", 30).is_safe


def period(start, owner="test"):
    return PeriodLog(id=str(uuid4()), health_profile_id=owner, start_date=start,
                     end_date=start + timedelta(days=3), flow="LIGHT")


def test_recent_periods(db):
    dates = [date.today() - timedelta(days=i*28+2) for i in reversed(range(25))]
    db.add_all([period(d) for d in dates] + [period(date.today(), "other")])
    db.flush()
    repo = PeriodLogRepository(db)
    assert [p.start_date for p in repo.list_by_profile_asc("test")] == dates[-24:]


def test_observed_periods():
    periods = [period(date.today() - timedelta(days=i*28)) for i in range(1, 4)]
    def symptom(day):
        return SymptomLog(symptom_code="CRAMPS", start_date=day)
    symptoms = [symptom(p.end_date) for p in periods]
    correlate = SymptomPatternEngine.find_cycle_correlations
    assert not correlate([symptoms[0], symptoms[0]], periods)
    assert not correlate(symptoms + [symptom(date.today()), symptom(date.today()-timedelta(days=2))], periods)
    result = correlate(symptoms, periods)
    assert len(result) == 1 and result[0].occurrences == 3
    assert result[0].cycle_correlation
    periods[0].end_date = periods[1].end_date = None
    assert not correlate(symptoms, periods)
