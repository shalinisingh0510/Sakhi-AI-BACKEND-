from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.dependencies import get_ai_service, get_current_user
from app.db.dependencies import get_db
from app.models.activity import ActivityLog
from app.models.energy_log import EnergyLog
from app.models.menstrual_cycle import PeriodLog
from app.models.mood_log import MoodLog
from app.models.nutrition import NutritionLog, NutritionLogItem
from app.models.symptom_log import SymptomLog
from app.services.ai import AIService
from app.services.auth import StoredUser
from app.services.longitudinal.data_service import LongitudinalDataService

router = APIRouter(tags=["health-history-chat"])


class HistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class HistoryQuestion(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    days: Literal[7, 30, 90] = 30
    history: list[HistoryTurn] = Field(default_factory=list, max_length=6)
    topic: Literal["cycle", "symptoms", "mood", "energy", "nutrition", "activity"]


def history_query(topic):
    if topic == "nutrition":
        return NutritionLog, NutritionLog.log_date, select(
            NutritionLog.log_date, NutritionLog.meal_type,
            func.sum(NutritionLogItem.calories_snapshot).label("logged_calories"),
        ).join(NutritionLogItem, NutritionLog.id == NutritionLogItem.nutrition_log_id).group_by(
            NutritionLog.id, NutritionLog.log_date, NutritionLog.meal_type
        )
    model, day, fields = {
        "cycle": (PeriodLog, PeriodLog.start_date, [PeriodLog.end_date, PeriodLog.flow]),
        "symptoms": (SymptomLog, SymptomLog.start_date, [SymptomLog.symptom_code, SymptomLog.severity]),
        "mood": (MoodLog, MoodLog.log_date, [MoodLog.mood_code, MoodLog.intensity]),
        "energy": (EnergyLog, EnergyLog.log_date, [EnergyLog.energy_level]),
        "activity": (ActivityLog, ActivityLog.activity_date, [ActivityLog.duration_minutes, ActivityLog.intensity]),
    }[topic]
    return model, day, select(day, *fields)


@router.post("/health-history/question")
def ask_health_history(
    payload: HistoryQuestion,
    user: StoredUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    ai: AIService = Depends(get_ai_service),
):
    question = payload.message.strip()
    if not question:
        raise HTTPException(422, "Enter a question.")
    profile = LongitudinalDataService(db).get_user_profile(user.id)
    if not profile:
        raise HTTPException(404, "Set up your health profile first.")
    if not profile.ai_health_personalization_enabled:
        raise HTTPException(403, "Enable AI personalization to use health history.")
    if payload.topic in {"cycle", "nutrition", "activity"} and not getattr(profile, f"{payload.topic}_tracking_enabled"):
        raise HTTPException(403, "This tracking category is disabled.")
    today = date.today()
    birth = profile.date_of_birth
    if birth is None:
        raise HTTPException(403, "Health history is unavailable for this profile.")
    age = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    if age < 18:
        raise HTTPException(403, "Health history is unavailable for this profile.")
    start = today - timedelta(days=payload.days - 1)
    model, day, statement = history_query(payload.topic)
    rows = db.execute(statement.where(
        model.health_profile_id == profile.id, day.between(start, today),
    ).order_by(day.desc()).limit(201)).mappings().all()
    records = [
        {key: value.isoformat() if isinstance(value, date) else value for key, value in row.items()}
        for row in rows[:200]
    ]
    window = {"start": start.isoformat(), "end": today.isoformat(), "topic": payload.topic}
    context = {"age": age, **window, "records": records, "truncated": len(rows) > 200}
    result = ai.answer_health_history(
        message=question,
        language=user.preferred_language,
        context=context,
        history=[turn.model_dump() for turn in payload.history],
    )
    return {"answer": result.answer, **window, "records_used": len(records), "truncated": len(rows) > 200}
