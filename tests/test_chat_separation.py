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
    period = client.get(base + "/cycles/periods", headers=headers).json()[0]
    period_url = base + "/cycles/periods/" + period["id"]
    saved = client.patch(period_url, headers=headers, json={"end_date": date.today().isoformat(), "flow": "SPOTTING"})
    assert saved.json()["flow"] == "SPOTTING"
    cleared = client.patch(period_url, headers=headers, json={"end_date": None})
    assert cleared.json()["end_date"] is None
    assert client.delete(period_url, headers=headers).status_code == 204


def test_dashboard_and_checkin_share_selected_local_day(db):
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

    from sqlalchemy import select
    from app.models.gamification import UserGamification
    assert client.post("/api/v1/wellness/check-in", json={
        "log_date": previous_day, "energy": {"log_date": previous_day, "energy_level": "HIGH"},
    }, headers=headers).status_code == 200
    progress = db.scalar(select(UserGamification).where(UserGamification.user_id == auth["user"]["id"]))
    assert progress.xp == 10


def test_seeded_food_can_be_logged_edited_and_deleted(db):
    from app.services.nutrition_service import NutritionService

    client = TestClient(app)
    auth = client.post("/api/v1/auth/register", json={
        "email": "nutrition@example.com", "name": "Nutrition User", "password": "test-pass-123"
    }).json()
    headers = {"Authorization": f"Bearer {auth['access_token']}"}
    base = "/api/v1/nutrition"
    service = NutritionService(db)
    assert service.seed_food_database("test")["foods_added"] > 0
    assert service.seed_food_database("test")["skipped"] is True
    assert client.post("/api/v1/health-profile", headers=headers, json={"date_of_birth": "2000-01-01"}).status_code == 201
    foods = client.get(base + "/foods", params={"q": "rice"}, headers=headers).json()["results"]
    entry = client.post(base + "/logs", headers=headers, json={
        "food_id": foods[0]["id"], "meal_type": "LUNCH", "log_date": date.today().isoformat(),
    })
    assert entry.status_code == 201, entry.text
    url = base + "/logs/items/" + entry.json()["id"]
    updated = client.patch(url, headers=headers, json={"quantity_servings": 2, "meal_type": "DINNER"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["quantity_servings"] == 2
    assert client.delete(url, headers=headers).status_code == 204


def test_energy_summary_reads_activity_with_nutrition_enabled_and_disabled():
    client = TestClient(app)
    auth = client.post("/api/v1/auth/register", json={
        "email": "activity@example.com", "name": "Activity User", "password": "test-pass-123"
    }).json()
    headers = {"Authorization": f"Bearer {auth['access_token']}"}
    day = date.today().isoformat()
    profile = client.post("/api/v1/health-profile", headers=headers, json={
        "date_of_birth": "2000-01-01", "height_cm": 165, "weight_kg": 65, "biological_sex": "FEMALE",
    })
    assert profile.status_code == 201, profile.text
    activity = client.post("/api/v1/activity", headers=headers, json={
        "activity_type": "walking", "duration_minutes": 12, "activity_date": day,
    })
    assert activity.status_code == 201, activity.text
    url = "/api/v1/energy/today?target_date=" + day
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["activity_summary"]["total_duration_minutes"] == 12
    assert data["total_estimated_expenditure"] > data["estimated_bmr"]
    assert client.patch("/api/v1/health-profile/permissions", headers=headers, json={
        "nutrition_tracking_enabled": False,
    }).status_code == 200
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["activity_summary"]["total_duration_minutes"] == 12
    assert response.json()["energy_balance"] is None
