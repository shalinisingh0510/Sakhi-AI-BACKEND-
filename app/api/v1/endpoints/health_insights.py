"""Opt-in, request-scoped insights. Only selected aggregate evidence leaves Sakhi."""
import json
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.db.dependencies import get_db
from app.domain.health.age_policy import AgePolicy
from app.domain.health.feature_policy import HealthFeaturePolicy
from app.models.activity import ActivityLog
from app.models.energy_log import EnergyLog
from app.models.journal import JournalEntry
from app.models.menstrual_cycle import PeriodLog
from app.models.mood_log import MoodLog
from app.models.nutrition import NutritionLog
from app.models.symptom_log import SymptomLog
from app.services.llm_manager.manager import LLMProviderManager
from app.services.llm_manager.models import ProviderName
from app.services.longitudinal.data_service import LongitudinalDataService

router = APIRouter(prefix="/health-history/insights", tags=["health-history-chat"])


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: Literal[7, 30, 90]
    end: date


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    logged: int
    previous: int
    focus: bool
    average_hours: float | None = None
    previous_hours: float | None = None
    low_energy_days: int | None = None


class InsightPick(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str
    action: Literal["track", "compare", "reflect"]


class InsightReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[InsightPick] = Field(min_length=1, max_length=2)


class Selection(Window):
    consent: Literal[True]
    evidence: dict[str, Evidence] = Field(min_length=1, max_length=8)


def snapshot(window, user, db):
    profile = LongitudinalDataService(db).get_user_profile(user.id)
    if not profile:
        raise HTTPException(404, "Health profile required.")
    policy = HealthFeaturePolicy.build(age_policy=AgePolicy.from_dob(profile.date_of_birth), profile=profile)
    if not policy.can_use_ai_health_personalization():
        raise HTTPException(403, "Adult account and active permission required.")
    if abs((window.end - date.today()).days) > 1:
        raise HTTPException(422, "Check the local date.")
    start = window.end - timedelta(days=window.days - 1)
    prior = start - timedelta(days=window.days)
    setup = db.get(JournalEntry, (profile.id, "setup", ""))
    config = setup.value if setup else {}
    answers = config.get("answers", {})
    goal = config.get("goal")
    focus = set(answers.get("focus", "").split(" · "))
    priorities = set()
    if goal in ("Period & cycle", "Trying to conceive", "Contraception") or answers.get("regularity") == "No":
        priorities.add("cycle")
    if goal == "Track pregnancy":
        priorities.add("pregnancy")
    if goal == "Weight & nutrition" or answers.get("dietType"):
        priorities.add("nutrition")
    if "Track movement" in focus or answers.get("activity") or answers.get("wearable") == "Yes":
        priorities.add("activity")
    if goal == "Wellbeing & discharge" or focus.intersection({"Track mood and energy", "Manage symptoms and moods"}):
        priorities.update(["mood", "energy"])
    if "Track my energy" in focus or answers.get("impact energy or activity") == "Yes":
        priorities.add("energy")
    if (answers.get("sleepGoals") not in (None, "", "Nothing") or answers.get("impact sleep") == "Yes"
            or "Support sleep and wellbeing" in focus or "Sleep and energy" in answers.get("pregnancyTopics", "")):
        priorities.add("sleep")
    if (goal == "Understand discharge" or answers.get("symptoms") not in (None, "", "None")
            or any("symptom" in item.lower() for item in focus)):
        priorities.add("symptoms")

    sources = {"symptoms": (SymptomLog, SymptomLog.start_date), "mood": (MoodLog, MoodLog.log_date),
               "energy": (EnergyLog, EnergyLog.log_date)}
    if policy.can_use_cycle_tracking():
        sources["cycle"] = (PeriodLog, PeriodLog.start_date)
    if policy.can_use_activity_tracking():
        sources["activity"] = (ActivityLog, ActivityLog.activity_date)
    if policy.can_use_nutrition_tracking():
        sources["nutrition"] = (NutritionLog, NutritionLog.log_date)
    facts = {}
    for key, (model, day) in sources.items():
        columns = [func.count(distinct(day)).filter(day >= start), func.count(distinct(day)).filter(day < start)]
        if key == "energy":
            columns.append(func.count(distinct(day)).filter(day >= start, EnergyLog.energy_level.in_(["VERY_LOW", "LOW"])))
        current, previous, *extra = db.execute(select(*columns).where(
            model.health_profile_id == profile.id, day.between(prior, window.end))).one()
        facts[key] = Evidence(logged=current, previous=previous, focus=key in priorities,
                              low_energy_days=extra[0] if extra else None)

    for kind in ("sleep", "pregnancy"):
        if kind == "pregnancy" and (not policy.can_use_cycle_tracking() or kind not in priorities
                                    or not db.get(JournalEntry, (profile.id, "due", ""))):
            continue
        rows = db.execute(select(JournalEntry.day, JournalEntry.value).where(
            JournalEntry.profile_id == profile.id, JournalEntry.kind == kind,
            JournalEntry.day.between(prior.isoformat(), window.end.isoformat()))).all()
        current = [v for day, v in rows if day >= start.isoformat()]
        previous = [v for day, v in rows if day < start.isoformat()]

        def average(items):
            if kind == "sleep" and items:
                return round(sum(float(v["value"]) for v in items) / len(items), 1)
            return None

        facts[kind] = Evidence(logged=len(current), previous=len(previous), focus=kind in priorities,
                               average_hours=average(current), previous_hours=average(previous))
    return {k: v for k, v in facts.items() if v.logged or v.focus}


@router.post("/preview")
def preview(window: Window, response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return snapshot(window, user, db)


@router.post("")
def insights(body: Selection, request: Request, response: Response,
             user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    facts = snapshot(body, user, db)
    if any(facts.get(k) != v for k, v in body.evidence.items()):
        raise HTTPException(409, "Your data changed. Preview again.")
    chosen = body.evidence
    ranked = sorted(chosen, key=lambda k: (not chosen[k].logged, not chosen[k].focus, -chosen[k].logged, k))[:2]
    # The model can choose only supported insights and actions. Numerical facts
    # and all displayed language come from the verified, localized templates.
    options = {key: ["reflect", "track"] if v.logged else ["track"] for key, v in chosen.items()}
    for key, v in chosen.items():
        if v.logged >= 2 and v.previous >= 2:
            options[key].append("compare")
    fallback = [{"topic": k, "action": ("reflect" if chosen[k].low_energy_days else options[k][-1])} for k in ranked]
    if not any(v.logged for v in chosen.values()):
        return {"mode": "setup", "items": fallback}
    try:
        manager = LLMProviderManager(request.app.state.settings)
        # Prefer the configured JSON provider for this request only.
        manager.default_priority.sort(key=lambda name: name != ProviderName.GROQ)
        result = manager.generate_structured(
            response_model=InsightReport,
            system_prompt=(
                "Select the most useful personal tracking insights from the supplied evidence. "
                f"Return a JSON object with an items array of exactly {len(ranked)} distinct topics, "
                'each like {"topic":"sleep","action":"compare"}. Use only supplied topics and their allowed actions. '
                "Prioritize onboarding interests (focus) and observed logs. Include at least one topic with logs. "
                "Compare means review two periods of equal length, reflect means review context, track means add a log. "
                "logged and previous count days with entries, not symptoms or healthy days. Prefer compare when "
                "sleep averages differ, reflect for low energy, track for sparse logs. No diagnosis or medical advice."
            ),
            user_prompt=json.dumps({"days_per_window": body.days, "evidence": {
                k: v.model_dump(exclude_none=True) for k, v in chosen.items()}, "options": options}),
            temperature=0.1, max_tokens=2048)
        items = result.structured_data["items"]
        if (not isinstance(items, list) or len(items) != len(ranked)
                or any(set(i) != {"topic", "action"} or i["action"] not in options[i["topic"]] for i in items)
                or len({i["topic"] for i in items}) != len(items)
                or not any(chosen[i["topic"]].logged for i in items)):
            raise ValueError("Invalid selection")
    except Exception:
        return {"mode": "summary", "items": fallback}
    return {"mode": "ai", "items": items}
