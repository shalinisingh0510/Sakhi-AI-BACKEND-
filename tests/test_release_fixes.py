from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from app.main import app
from app.api.v1.endpoints.voice import get_stt_service
from app.services.email import SMTPEmailBackend
from app.models.subscription import SubscriptionPlan

BASE = "/api/v1"
ACCOUNT = {"email": "test@example.com", "name": "Test", "password": "test-pass-123"}


@pytest.fixture
def client():
    return TestClient(app, base_url="http://test")


def register(client):
    response = client.post(BASE + "/auth/register", json=ACCOUNT)
    assert response.status_code == 201
    return response.json()


def headers(session):
    return {"Authorization": "Bearer " + session["access_token"]}


def test_public_identity_boundaries(client, monkeypatch):
    assert client.post(BASE + "/auth/register", json={**ACCOUNT, "role": "admin"}).status_code == 422
    assert client.post(BASE + "/auth/google", json={"email": ACCOUNT["email"]}).status_code == 422
    assert client.get(BASE + "/auth/me", headers={"Authorization": "Bearer demo-token-123"}).status_code == 401
    monkeypatch.setattr(app.state.settings, "google_client_id", "client-id")
    verifier = Mock(return_value={"email_verified": False, "email": ACCOUNT["email"], "sub": "abc"})
    monkeypatch.setattr("google.oauth2.id_token.verify_oauth2_token", verifier)
    assert client.post(BASE + "/auth/google", json={"credential": "test"}).status_code == 400
    verifier.return_value["email_verified"] = True
    assert client.post(BASE + "/auth/google", json={"credential": "test"}).json()["user"]["role"] == "user"
    assert verifier.call_args.kwargs["audience"] == "client-id"


def test_atomic_onboarding_age_and_erasure(client, db):
    session = register(client)
    auth = headers(session)
    url = BASE + "/health-profile/onboarding"
    today = date.today()
    payload = {
        "profile": {"date_of_birth": str(today - timedelta(days=13 * 365))},
        "period": {"start_date": str(today - timedelta(days=5)), "flow": "SPOTTING",
                   "notes": '{"moods":["calm"],"symptoms":["cramps"]}'},
        "conditions": [{"condition_code": "ANEMIA", "display_name": "Anemia"}],
    }
    assert client.post(url, headers=auth, json=payload).status_code == 422
    payload["profile"] = {"date_of_birth": "2000-05-05", "cycle_tracking_enabled": False}
    assert client.post(url, headers=auth, json=payload).status_code == 403
    assert client.get(BASE + "/health-profile", headers=auth).status_code == 404
    payload["profile"]["cycle_tracking_enabled"] = True
    response = client.post(url, headers=auth, json=payload)
    assert response.status_code == 201, response.text
    logs = client.get(BASE + "/cycles/periods", headers=auth).json()
    assert logs[0]["flow"] == "SPOTTING" and logs[0]["notes"] == payload["period"]["notes"]
    assert len(client.get(BASE + "/health-profile/conditions", headers=auth).json()) == 1
    assert client.delete(BASE + "/auth/me", headers=auth).status_code == 204
    for table in ("period_logs", "menstrual_cycles", "cycle_predictions", "health_profiles", "health_conditions", "users"):
        assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0


def test_password_recovery_single_use_and_session_revocation(client, monkeypatch):
    session = register(client)
    mail = Mock(spec=SMTPEmailBackend)
    monkeypatch.setattr(app.state.email_service, "_backend", mail)
    response = client.post(BASE + "/auth/forgot-password", json={"email": ACCOUNT["email"]})
    assert response.status_code == 200
    token = mail.send.call_args.args[0].body_text.split("#token=")[1]
    body = {"token": token, "password": "my-new-password"}
    assert client.post(BASE + "/auth/reset-password", json=body).status_code == 204
    assert client.post(BASE + "/auth/reset-password", json=body).status_code == 400
    assert client.get(BASE + "/auth/me", headers=headers(session)).status_code == 401
    assert client.post(BASE + "/auth/refresh", json={"refresh_token": session["refresh_token"]}).status_code == 401
    assert client.post(BASE + "/auth/login", json={**ACCOUNT, "password": body["password"]}).status_code == 200


def test_voice_and_logout_pair(client, monkeypatch):
    session = register(client)
    auth = headers(session)
    monkeypatch.setitem(app.dependency_overrides, get_stt_service, lambda: Mock(transcribe=Mock(return_value="hello")))
    response = client.post(BASE + "/chat/voice/transcribe", headers=auth, files={"file": ("voice.webm", b"abc", "audio/webm")})
    assert response.json()["text"] == "hello"
    body = {"refresh_token": session["refresh_token"]}
    assert client.post(BASE + "/auth/logout", headers=auth, json=body).status_code == 204
    assert client.post(BASE + "/auth/refresh", json=body).status_code == 401
    assert client.get(BASE + "/auth/me", headers=auth).status_code == 401


def test_trial_and_verified_billing(client, db, monkeypatch):
    session = client.post(BASE + "/auth/anonymous", json={}).json()
    auth = headers(session)
    user_id = session["user"]["id"]
    url = BASE + "/subscriptions"
    assert client.get(url + "/access", headers=auth).json()["remaining"] > 0
    db.execute(text("UPDATE users SET created_at=:ts WHERE id=:uid"),
               {"ts": (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(), "uid": user_id})
    db.add(SubscriptionPlan(id="monthly", price=99, currency="INR", name="Pro", interval="month"))
    db.commit()
    assert client.post(BASE + "/conversations", headers=auth, json={"initial_message": "Hello"}).status_code == 402
    monkeypatch.setattr(app.state.settings, "stripe_secret_key", SecretStr("test"))
    monkeypatch.setattr(app.state.settings, "stripe_webhook_secret", SecretStr("test"))
    assert client.post(url + "/webhook", json={}).status_code == 400
    checkout = Mock(return_value=SimpleNamespace(url="https://checkout.stripe.com/test", id="checkout"))
    monkeypatch.setattr("stripe.checkout.Session.create", checkout)
    assert client.post(url + "/checkout", headers=auth, json={"plan_id": "monthly"}).json()["transaction_id"] == "checkout"
    assert not client.get(url + "/access", headers=auth).json()["paid"]
    event = SimpleNamespace(type="customer.subscription.created", data=SimpleNamespace(object=SimpleNamespace(id="sub")))
    monkeypatch.setattr("stripe.Webhook.construct_event", Mock(return_value=event))
    import stripe
    obj = stripe.Subscription.construct_from({
        "metadata": {"user_id": user_id, "plan_id": "monthly"}, "id": "sub", "status": "active",
        "items": {"data": [{"price": {"currency": "inr", "unit_amount": 9900, "recurring": {"interval": "month"}},
                             "current_period_end": int(datetime.now(timezone.utc).timestamp()) + 3600}]},
    }, "test")
    monkeypatch.setattr("stripe.Subscription.retrieve", Mock(return_value=obj))
    assert client.post(url + "/webhook", json={}).status_code == 200
    assert client.get(url + "/access", headers=auth).json()["paid"]


def test_logout_revokes_refresh_even_after_access_expires(client):
    session = register(client)
    body = {"refresh_token": session["refresh_token"]}
    assert client.post(BASE + "/auth/logout", headers={"Authorization": "Bearer expired"}, json=body).status_code == 204
    assert client.post(BASE + "/auth/refresh", json=body).status_code == 401


def test_journal_onboarding_and_partner_isolation(client):
    owner = headers(register(client))
    other = client.post(BASE + "/auth/register", json={**ACCOUNT, "email": "other@example.com"})
    assert other.status_code == 201
    partner = headers(other.json())
    profile = {"date_of_birth": "2000-05-05"}
    due = str(date.today() + timedelta(days=210))
    for auth, setup in [(owner, {"goal": "Pregnancy", "due": due, "answers": {"history": "Private"}}),
                        (partner, {"goal": "Wellbeing"})]:
        response = client.post(BASE + "/health-profile/onboarding", headers=auth,
                               json={"profile": profile, "setup": setup})
        assert response.status_code == 201, response.text
    assert client.get(BASE + "/cycles/periods", headers=owner).json() == []
    journal = BASE + "/journal"
    day = str(date.today())
    entry = {"kind": "sleep", "day": day, "value": "7.5"}
    assert client.put(journal + "/entries", headers=owner, json={"entries": [entry]}).status_code == 200
    code = client.post(journal + "/invite", headers=owner).json()["code"]
    assert client.post(journal + "/pair", headers=partner, json={"code": code}).status_code == 200
    assert client.post(journal + "/pair", headers=partner, json={"code": code}).status_code == 422
    view = client.get(journal, headers=partner).json()
    assert view["sharedWeek"] == 10 and view["due"] is None and view["entries"] == []
    assert view["setup"]["answers"] == {}
    assert not client.delete(journal + "/sleep/" + day, headers=partner).json()["removed"]
    assert client.get(journal, headers=owner).json()["entries"][0]["value"] == "7.5"
    assert client.delete(journal + "/due/profile", headers=owner).status_code == 200
    assert client.get(journal, headers=partner).json()["sharedWeek"] is None
    assert client.delete(BASE + "/auth/me", headers=owner).status_code == 204


def test_report_requires_explicit_matching_preview(client, monkeypatch):
    from types import SimpleNamespace
    from app.services.llm_manager.manager import LLMProviderManager
    auth = headers(register(client))
    answers = {"focus": "Private goal", "careTeam": "Private care", "sleepHours": "7–9 hours"}
    result = client.post(BASE + "/health-profile/onboarding", headers=auth, json={
        "profile": {"date_of_birth": "2000-05-05"}, "setup": {"goal": "Private", "answers": answers}})
    assert result.status_code == 201
    calls = []
    def generate(self, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(content="OK")
    monkeypatch.setattr(LLMProviderManager, "generate_text", generate)
    url = BASE + "/journal/setup-report"
    body = {"consent": True, "language": "hi", "answers": {"sleepHours": answers["sleepHours"]}}
    for invalid in [{}, dict(body, consent=False), dict(body, answers=answers),
                    dict(body, answers={"sleepHours": "changed"})]:
        assert client.post(url, headers=auth, json=invalid).status_code == 422
    assert not calls
    assert client.post(url, headers=auth, json=body).status_code == 200
    assert len(calls) == 1 and "Private" not in calls[0]["user_prompt"]
    assert "sleepHours" in calls[0]["user_prompt"] and "hi" in calls[0]["system_prompt"]


def test_hub_preferences_are_private_and_validated(client):
    owner = headers(register(client))
    other = headers(client.post(BASE + "/auth/register", json={**ACCOUNT, "email": "hub@example.com"}).json())
    for auth in (owner, other):
        result = client.post(BASE + "/health-profile/onboarding", headers=auth,
                             json={"profile": {"date_of_birth": "2000-01-01"}, "setup": {"goal": "Cycle"}})
        assert result.status_code == 201
    url = BASE + "/journal"
    prefs = {"pinned": ["sleep", "weight"], "hidden": ["steps"], "stories": False}
    assert client.put(url + "/hub", headers=owner, json=prefs).json() == prefs
    for invalid in [["steps"], ["sleep", "sleep"], ["intimacy"], ["check", "weight", "pulse", "cycle"]]:
        assert client.put(url + "/hub", headers=owner, json=dict(prefs, pinned=invalid)).status_code == 422
    assert client.get(url, headers=owner).json()["hub"] == prefs
    assert client.get(url, headers=other).json()["hub"] == {"pinned": [], "hidden": [], "stories": True}
    assert client.get(url, headers=owner).json()["entries"] == []


def test_bilingual_practice_is_private_and_idempotent(client):
    url = BASE + "/learning/practice/state"
    owner = headers(register(client))
    other = headers(client.post(BASE + "/auth/register", json={**ACCOUNT, "email": "other@example.com"}).json())
    assert client.get(url).status_code in (401, 403)
    for action in ["save", "complete", "complete", "unsave"]:
        result = client.put(url, headers=owner, json={"lesson": "cycle", "action": action})
        assert result.status_code == 200
        assert result.json()["saved"] == (action != "unsave")
    assert client.get(url, headers=owner).json() == {"cycle": {"completed": True, "saved": False}}
    assert client.get(url, headers=other).json() == {}
    assert client.put(url, headers=owner, json={"lesson": "cycle", "action": "save", "answer": 1}).status_code == 422
    assert client.put(url, headers=owner, json={"lesson": "unknown", "action": "complete"}).status_code == 422


def test_selected_insights(client, monkeypatch):
    from app.services.llm_manager.manager import LLMProviderManager
    auth = headers(register(client))
    url = BASE + "/health-history/insights"
    window = {"days": 7, "end": str(date.today())}
    calls = []
    def generate(self, **kwargs):
        calls.append(kwargs["user_prompt"])
        report = kwargs["response_model"].model_validate({"items": [{"topic": "sleep", "action": "compare"}]})
        return SimpleNamespace(structured_data=report.model_dump())
    monkeypatch.setattr(LLMProviderManager, "generate_structured", generate)
    result = client.post(BASE + "/health-profile/onboarding", headers=auth, json={
        "profile": {"date_of_birth": "2000-05-05"},
        "setup": {"goal": "Period & cycle", "answers": {"sleepGoals": "Private"}}})
    assert result.status_code == 201
    def preview():
        return client.post(url + "/preview", headers=auth, json=window)
    assert preview().status_code == 403
    permissions = BASE + "/health-profile/permissions"
    client.patch(permissions, headers=auth, json={"ai_health_personalization_enabled": True})
    before = preview().json()
    body = dict(window, consent=True, evidence=before)
    assert client.post(url, headers=auth, json=body).json()["mode"] == "setup"
    entries = [{"kind": "sleep", "day": str(date.today() - timedelta(days=i)),
                "value": str(hours), "note": "Private"} for i, hours in [(0, 6), (6, 7), (7, 8), (13, 8), (14, 9)]]
    assert client.put(BASE + "/journal/entries", headers=auth, json={"entries": entries}).status_code == 200
    assert client.post(url, headers=auth, json=body).status_code == 409
    facts = preview().json()
    assert facts["cycle"]["focus"]
    sleep = facts["sleep"]
    assert sleep["focus"] and sleep["logged"] == sleep["previous"] == 2
    assert sleep["average_hours"] == 6.5 and sleep["previous_hours"] == 8
    body["evidence"] = {"sleep": sleep}
    assert client.post(url, headers=auth, json=dict(body, consent=False)).status_code == 422
    assert not calls
    assert client.post(url, headers=auth, json=body).json()["mode"] == "ai"
    assert all(s not in calls[0] for s in ["Private", "cycle", window["end"]])
    monkeypatch.setattr(LLMProviderManager, "generate_structured", lambda *a, **kw: SimpleNamespace(structured_data={"items": [{"topic": "cycle", "action": "compare"}]}))
    assert client.post(url, headers=auth, json=body).json()["mode"] == "summary"
    client.patch(permissions, headers=auth, json={"ai_health_personalization_enabled": False})
    assert client.post(url, headers=auth, json=body).status_code == 403


def test_calendar_and_patterns_isolation(client, db):
    from uuid import uuid4
    from app.models.health_profile import HealthProfile
    from app.models.menstrual_cycle import PeriodLog
    from app.models.symptom_log import SymptomLog

    owner = headers(register(client))
    other = headers(client.post(BASE + "/auth/register", json={**ACCOUNT, "email": "second@example.com"}).json())
    profile = {"date_of_birth": "2000-01-01", "cycle_tracking_enabled": True}
    for auth in (owner, other):
        r = client.post(BASE + "/health-profile/onboarding", headers=auth, json={"profile": profile})
        assert r.status_code == 201, r.text
    user = client.get(BASE + "/auth/me", headers=owner).json()
    pid = db.query(HealthProfile).filter_by(user_id=user["id"]).one().id
    today = date.today()
    for i in range(25):
        start = today - timedelta(days=3 + i*28)
        db.add(PeriodLog(id=str(uuid4()), health_profile_id=pid, start_date=start,
                         end_date=start + timedelta(days=3), flow="LIGHT"))
        if i < 3:
            db.add(SymptomLog(id=str(uuid4()), health_profile_id=pid, symptom_code="CRAMPS",
                              start_date=start + timedelta(days=3), category="PAIN", severity="MILD"))
    db.commit()
    assert client.get(BASE + "/cycles/current", headers=owner).json()["current_cycle_day"] == 4
    patterns = BASE + "/wellness/patterns?time_range=90d"
    match = client.get(patterns, headers=owner).json()["symptom_patterns"][0]
    assert match["period_occurrences"] == match["periods_observed"] == 3
    assert not client.get(patterns, headers=other).json()["symptom_patterns"]
    calendar = BASE + f"/cycles/calendar?year={today.year}&month={today.month}"
    current = client.get(calendar, headers=owner).json()["days"][today.day-1]
    assert current["is_period_day"] and current["symptom_codes"] == ["CRAMPS"]
    assert current["period_id"]
    assert not any(d["period_id"] or d["symptom_codes"] for d in client.get(calendar, headers=other).json()["days"])
    old = BASE + f"/cycles/calendar?year={start.year}&month={start.month}"
    assert client.get(old, headers=owner).json()["days"][start.day-1]["is_period_day"]
    client.patch(BASE + "/health-profile/permissions", headers=owner, json={"cycle_tracking_enabled": False})
    assert client.get(calendar, headers=owner).status_code == 403
    assert client.get(patterns, headers=owner).json()["symptom_patterns"][0]["cycle_correlation"] is None
