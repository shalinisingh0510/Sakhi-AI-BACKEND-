from datetime import date
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app.main import app
from app.schemas.ai import StructuredAIResponse


def test_chat_and_history_are_separate_and_consent_gated(monkeypatch):
    client = TestClient(app)
    auth = client.post("/api/v1/auth/register", json={
        "email": "history@example.com", "name": "History User", "password": "test-pass-123"
    }).json()
    headers = {"Authorization": f"Bearer {auth['access_token']}"}
    base = "/api/v1"
    question = {"message": "What periods were logged?", "topic": "cycle"}
    endpoint = base + "/health-history/question"
    assert client.post(endpoint, json=question).status_code == 401
    assert client.post(endpoint, json=question, headers=headers).status_code == 404
    assert client.post(base + "/health-profile", json={"date_of_birth": "2000-01-01"}, headers=headers).status_code == 201
    assert client.post(endpoint, json=question, headers=headers).status_code == 403
    assert client.patch(base + "/health-profile/permissions", json={
        "ai_health_personalization_enabled": True
    }, headers=headers).status_code == 200
    assert client.post(endpoint, json=question, headers=headers).json()["records_used"] == 0
    assert client.post(base + "/cycles/periods", json={
        "start_date": date.today().isoformat(), "flow": "LIGHT"
    }, headers=headers).status_code == 201
    provider = Mock()
    provider.generate_reply.return_value = StructuredAIResponse(answer="Found one entry.")
    monkeypatch.setattr(app.state.ai_service, "_provider", provider)
    response = client.post(endpoint, json=question, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["records_used"] == 1
    assert provider.generate_reply.call_args.kwargs["health_context"]["records"][0]["flow"] == "LIGHT"
    assert client.get(base + "/conversations", headers=headers).json() == []
    response = client.post(base + "/conversations", headers=headers, json={"initial_message": "Hello!"})
    assert response.status_code == 201, response.text
    assert provider.generate_reply.call_args.kwargs["health_context"] is None


def test_dashboard_and_checkin_share_selected_local_day():
    from datetime import timedelta

    client = TestClient(app)
    auth = client.post("/api/v1/auth/register", json={
        "email": "wellness@example.com", "name": "Wellness User", "password": "test-pass-123"
    }).json()
    headers = {"Authorization": f"Bearer {auth['access_token']}"}
    previous_day = (date.today() - timedelta(days=1)).isoformat()
    assert client.post("/api/v1/health-profile", json={
        "date_of_birth": "2000-01-01", "ai_health_personalization_enabled": True,
    }, headers=headers).status_code == 201
    saved = client.post("/api/v1/wellness/check-in", json={
        "log_date": previous_day, "energy": {"log_date": previous_day, "energy_level": "HIGH"},
    }, headers=headers)
    assert saved.status_code == 200, saved.text
    params = {"local_date": previous_day}
    dashboard = client.get("/api/v1/wellness/dashboard", params=params, headers=headers).json()
    assert dashboard["profile"]["ai_health_personalization_enabled"] is True
    assert dashboard["today"]["energy"] == "HIGH"
    checkin = client.get("/api/v1/wellness/check-in/today", params=params, headers=headers).json()
    assert checkin["energy"]["energy_level"] == "HIGH"
