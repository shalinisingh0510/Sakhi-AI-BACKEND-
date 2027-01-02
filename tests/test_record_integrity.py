from datetime import date, timedelta
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app, base_url="http://test")
BASE = "/api/v1"
TODAY = date.today()


def account(name="local"):
    auth = client.post(BASE + "/auth/register", json={
        "email": name+"@example.com", "name": "Test", "password": "test-pass-123"
    }).json()
    headers = {"Authorization": "Bearer " + auth["access_token"]}
    assert client.post(BASE + "/health-profile", headers=headers, json={
        "date_of_birth": "2000-01-01", "cycle_tracking_enabled": True
    }).status_code == 201
    return headers


def test_checkin_preserves_other_writes_and_metadata():
    auth = account()
    day = str(TODAY)
    url = BASE + "/wellness/check-in"
    def save(**values):
        return client.post(url, headers=auth, json={"log_date": day, **values})
    symptom = {"symptom_code": "HEADACHE", "category": "GENERAL", "severity": "MODERATE", "start_date": day}
    original = client.post(BASE + "/wellness/symptoms", headers=auth,
                           json=dict(symptom, notes="retain", end_date=day)).json()
    mood = {"mood_code": "CALM", "log_date": day}
    saved = save(mood=dict(mood, intensity="HIGH", notes="preserve"), symptoms=[])
    assert saved.status_code == 200, saved.text
    assert saved.json()["symptoms"] == [original]
    saved = save(mood=mood, symptoms=[symptom]).json()
    assert saved["symptoms"] == [original]
    assert saved["mood"]["intensity"] == "HIGH" and saved["mood"]["notes"] == "preserve"
    ref = {k: original[k] for k in ("id", "updated_at")}
    changed = save(symptom_changes=[dict(ref, severity="MILD")]).json()["symptoms"][0]
    assert changed["id"] == ref["id"] and changed["notes"] == "retain" and changed["end_date"] == day
    assert changed["severity"] == "MILD"
    assert save(mood=dict(mood, mood_code="SAD"), symptom_changes=[dict(ref, remove=True)]).status_code == 409
    removal = {"id": changed["id"], "updated_at": changed["updated_at"], "remove": True}
    assert client.post(url, headers=account("other"), json={"log_date": day, "symptom_changes": [removal]}).status_code == 409
    result = save(symptom_changes=[removal]).json()
    assert not result["symptoms"] and result["mood"]["mood_code"] == "CALM"
    assert len(save(symptoms=[symptom, symptom]).json()["symptoms"]) == 1
    assert len(save(symptoms=[symptom]).json()["symptoms"]) == 1


def test_dashboard_and_current_cycle_as_of_local_day():
    auth = account()
    period = BASE + "/cycles/periods"
    def read(path, day):
        r = client.get(BASE + path, headers=auth, params={"local_date": str(day)})
        assert r.status_code == 200, r.text
        return r.json()
    before = TODAY - timedelta(days=1)
    assert client.post(period, headers=auth, json={"start_date": str(TODAY)}).status_code == 201
    dashboard = read("/wellness/dashboard", before)
    assert dashboard["profile"]["is_complete"] and dashboard["cycle"]["cycle_day"] is None
    assert read("/cycles/current", before)["data_quality"] == "NO_DATA"
    assert read("/wellness/dashboard", TODAY)["cycle"]["cycle_day"] == 1
    assert read("/cycles/current", TODAY + timedelta(days=1))["current_cycle_day"] == 2
    older = TODAY - timedelta(days=28)
    assert client.post(period, headers=auth, json={"start_date": str(older)}).status_code == 201
    view = read("/cycles/current", before)
    assert view["latest_period_start"] == str(older) and view["current_cycle_day"] == 28
    assert view["completed_cycles_count"] == 0 and view["estimated_next_period"] is None


def test_period_intervals_and_forecast_integrity():
    auth = account()
    url = BASE + "/cycles/periods"
    def post(first, last=None):
        return client.post(url, headers=auth, json={
            "start_date": str(TODAY + timedelta(days=first)),
            "end_date": str(TODAY + timedelta(days=last)) if last is not None else None,
        })
    def summary():
        return client.get(BASE + "/cycles/current", headers=auth).json()
    rows = [post(d, d+4).json() for d in (-90, -62, -34, -6)]
    before = summary()
    assert before["current_cycle_day"] == 7
    assert before["estimated_next_period"]["date"] == str(TODAY + timedelta(days=22))
    for first, last in [(-4, None), (-5, -3), (-7, -6), (-7, -1), (-2, 0), (-6, None)]:
        assert post(first, last).status_code == 409
    edit = url + "/" + rows[2]["id"]
    assert client.patch(edit, headers=auth, json={"end_date": str(TODAY)}).status_code == 409
    tomorrow = str(TODAY + timedelta(days=1))
    assert post(-1, 1).status_code == 422
    assert client.patch(edit, headers=auth, json={"end_date": tomorrow}).status_code == 422
    assert summary() == before
    assert client.patch(edit, headers=auth, json={"end_date": rows[2]["end_date"]}).status_code == 200
    adjacent = post(-1)
    assert adjacent.status_code == 201
    assert client.delete(url + "/" + adjacent.json()["id"], headers=auth).status_code == 204
    assert summary() == before
    assert client.post(url, headers=account("other"), json={"start_date": rows[2]["start_date"]}).status_code == 201


def test_concurrent_period_submissions():
    from concurrent.futures import ThreadPoolExecutor
    auth = account()
    url = BASE + "/cycles/periods"
    def create(offset):
        return TestClient(app, base_url="http://test").post(url, headers=auth, json={
            "start_date": str(TODAY - timedelta(days=offset)), "end_date": str(TODAY)
        }).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, [2, 3])) == [201, 409]
    assert len(client.get(url, headers=auth).json()) == 1


def test_legacy_overlaps_pause_estimates_until_corrected(db):
    from uuid import uuid4
    from app.models.menstrual_cycle import PeriodLog
    auth = account()
    url = BASE + "/cycles/periods"
    for days in (62, 34, 6):
        start = TODAY - timedelta(days=days)
        record = client.post(url, headers=auth, json={"start_date": str(start),
                            "end_date": str(start+timedelta(days=3))}).json()
    conflicting = str(uuid4())
    db.add(PeriodLog(id=conflicting, health_profile_id=record["health_profile_id"],
                     flow="LIGHT", start_date=TODAY-timedelta(days=4)))
    db.commit()
    current = BASE + "/cycles/current"
    data = client.get(current, headers=auth).json()
    assert data["needs_period_review"] and not data["estimated_next_period"]
    assert client.delete(url + "/" + conflicting, headers=auth).status_code == 204
    assert client.get(current, headers=auth).json()["estimated_next_period"]
