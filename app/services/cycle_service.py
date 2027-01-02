"""Cycle Service — orchestration layer.

Responsibilities:
  * Access control (via HealthPrivacyGate & HealthFeaturePolicy)
  * Period log CRUD
  * Synchronous trigger of CycleEngine
  * Transaction management

This service never makes AI calls.
Sensitive values (period dates, notes, flow) are NEVER logged.
"""

from __future__ import annotations

import logging
import calendar
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.db.transaction import transactional
from app.models.symptom_log import SymptomLog
from app.domain.health.age_policy import AgePolicy
from app.domain.health.feature_policy import HealthFeaturePolicy
from app.domain.health.privacy import HealthPrivacyGate
from app.models.health_profile import HealthProfile
from app.models.menstrual_cycle import CyclePrediction, MenstrualCycle, PeriodLog
from app.repositories.cycle import (
    CyclePredictionRepository,
    MenstrualCycleRepository,
    PeriodLogRepository,
)
from app.repositories.health import HealthProfileRepository
from app.schemas.cycle import (
    CalendarDay,
    CalendarResponse,
    CurrentCycleResponse,
    CyclePredictionResponse,
    CycleStatisticsResponse,
    EstimatedDate,
    EstimatedWindow,
    MenstrualCycleResponse,
    PeriodLogCreate,
    PeriodLogResponse,
    PeriodLogUpdate,
)
from app.services import cycle_engine

logger = logging.getLogger("sakhi.cycle")


class CycleServiceError(Exception):
    pass


class PeriodDuplicateError(CycleServiceError):
    pass


class PeriodNotFoundError(CycleServiceError):
    pass


class CycleService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._health_repo = HealthProfileRepository(session)
        self._period_repo = PeriodLogRepository(session)
        self._cycle_repo = MenstrualCycleRepository(session)
        self._prediction_repo = CyclePredictionRepository(session)

    # ------------------------------------------------------------------------
    # Authorization
    # ------------------------------------------------------------------------

    def _assert_cycle_access(self, user_id: str) -> HealthProfile:
        """Enforce all Phase 1 policies before allowing cycle access.

        1. Fetch health profile by authenticated user_id.
        2. Build AgePolicy.
        3. Build FeaturePolicy.
        4. Check can_use_cycle_tracking().
        5. Verify ownership (sanity check).

        Returns:
            The authorized HealthProfile.
        Raises:
            HTTPException 404 if no profile.
            HTTPException 403 if feature disabled or underage.
        """
        profile = self._health_repo.get_by_user_id(user_id)
        if not profile:
            raise HTTPException(
                status_code=404,
                detail="Health profile required to use the cycle tracker.",
            )

        gate = HealthPrivacyGate.from_profile(
            authenticated_user_id=user_id, profile=profile
        )
        gate.assert_owner(user_id)

        age_policy = AgePolicy.from_dob(profile.date_of_birth)
        feature_policy = HealthFeaturePolicy.build(
            age_policy=age_policy, profile=profile
        )

        if not feature_policy.can_use_cycle_tracking():
            raise HTTPException(
                status_code=403,
                detail="Cycle tracking is disabled or restricted.",
            )

        return profile

    # ------------------------------------------------------------------------
    # Read Methods
    # ------------------------------------------------------------------------

    def get_current_cycle(self, user_id: str, *, today: date | None = None) -> CurrentCycleResponse:
        profile = self._assert_cycle_access(user_id)
        
        age_policy = AgePolicy.from_dob(profile.date_of_birth)
        feature_policy = HealthFeaturePolicy.build(
            age_policy=age_policy, profile=profile
        )

        today = today or date.today()
        period_logs = self._period_repo.recent_as_of(profile.id, today)
        engine_logs = [
            cycle_engine.PeriodRecord(
                start_date=p.start_date,
                end_date=p.end_date if p.end_date and p.end_date <= today else None,
            )
            for p in period_logs
        ]
        # A later start can turn a prior cycle into a completed one in storage.
        # Rebuild from visible dates only, retaining the existing 12-cycle window.
        engine_cycles = [
            c for c in cycle_engine.rebuild_cycles_from_period_logs(engine_logs) if c.is_complete
        ][-12:]

        summary = cycle_engine.build_current_cycle_summary(
            period_logs=engine_logs,
            completed_cycles=engine_cycles,
            today=today,
            include_advanced_features=feature_policy.can_use_advanced_reproductive_features(),
        )

        # Map to Pydantic Response
        resp = CurrentCycleResponse(
            current_cycle_day=summary.current_cycle_day,
            latest_period_start=summary.latest_period_start,
            data_quality=summary.data_quality,  # type: ignore
            completed_cycles_count=summary.completed_cycles_count,
            irregularity_observation=summary.irregularity_observation,
        )

        # Keep historical records editable, but never forecast from conflicting starts.
        if any(a.end_date and a.end_date >= b.start_date for a, b in zip(period_logs, period_logs[1:])):
            resp.needs_period_review = True
            resp.current_cycle_day = None
            return resp

        if summary.estimated_next_period:
            resp.estimated_next_period = EstimatedDate(
                date=summary.estimated_next_period.date,
                confidence=summary.estimated_next_period.confidence,  # type: ignore
            )
        if summary.estimated_ovulation:
            resp.estimated_ovulation = EstimatedDate(
                date=summary.estimated_ovulation.date,
                confidence=summary.estimated_ovulation.confidence,  # type: ignore
            )
        if summary.estimated_fertile_window:
            resp.estimated_fertile_window = EstimatedWindow(
                start=summary.estimated_fertile_window.start,
                end=summary.estimated_fertile_window.end,
                confidence=summary.estimated_fertile_window.confidence,  # type: ignore
            )

        return resp

    def list_cycles(self, user_id: str, limit: int = 12) -> list[MenstrualCycleResponse]:
        profile = self._assert_cycle_access(user_id)
        cycles = self._cycle_repo.list_all_by_profile(profile.id, limit=limit)
        return [MenstrualCycleResponse.model_validate(c) for c in cycles]

    def get_statistics(self, user_id: str) -> CycleStatisticsResponse:
        profile = self._assert_cycle_access(user_id)
        completed = self._cycle_repo.list_completed_by_profile(profile.id)

        engine_cycles = [
            cycle_engine.CycleRecord(
                cycle_start_date=c.cycle_start_date,
                cycle_end_date=c.cycle_end_date,
                cycle_length_days=int(c.cycle_length_days) if c.cycle_length_days else None,
                period_duration_days=int(c.period_duration_days) if c.period_duration_days else None,
                is_complete=c.is_complete,
            )
            for c in completed
        ]

        if not engine_cycles:
            return CycleStatisticsResponse()

        avg_length = cycle_engine.calculate_average_cycle_length(engine_cycles)
        
        # Calculate avg duration safely
        durs = [c.period_duration_days for c in engine_cycles if c.period_duration_days]
        avg_dur = sum(durs) / len(durs) if durs else None

        lengths = [c.cycle_length_days for c in engine_cycles if c.cycle_length_days]
        shortest = min(lengths) if lengths else None
        longest = max(lengths) if lengths else None
        
        variability = cycle_engine.calculate_cycle_variability(engine_cycles)
        irregular = cycle_engine.detect_irregularity(engine_cycles)

        return CycleStatisticsResponse(
            average_cycle_length=avg_length,
            average_period_duration=avg_dur,
            shortest_cycle=shortest,
            longest_cycle=longest,
            cycle_variability_days=variability,
            completed_cycles=len(engine_cycles),
            has_irregular_pattern=irregular,
            irregularity_observation="Your recent cycles have varied more than usual." if irregular else None,
        )

    def get_calendar(self, user_id: str, year: int, month: int) -> CalendarResponse:
        """Build a month view from logged periods and current estimates."""
        profile = self._assert_cycle_access(user_id)
        today = date.today()
        last_day = calendar.monthrange(year, month)[1]
        first = date(year, month, 1)
        last = date(year, month, last_day)
        periods = self._period_repo.overlapping(profile.id, first, last)
        current = self.get_current_cycle(user_id, today=today)

        # Period duration is user-entered when available. If it is unknown,
        # show only the recorded start day instead of inventing duration.
        symptoms: dict[date, set[str]] = {}
        rows = self._session.query(SymptomLog.start_date, SymptomLog.symptom_code).filter(
            SymptomLog.health_profile_id == profile.id, SymptomLog.start_date.between(first, last)
        )
        for start, code in rows:
            symptoms.setdefault(start, set()).add(code)

        logged_days: dict[date, PeriodLog] = {}
        for period in periods:
            end = period.end_date or period.start_date
            cursor = max(first, period.start_date)
            while cursor <= min(end, last):
                logged_days[cursor] = period
                cursor += timedelta(days=1)

        estimated_period_days: set[date] = set()
        if current.estimated_next_period:
            typical_duration = next(
                (int(c.period_duration_days) for c in self._cycle_repo.list_completed_by_profile(profile.id)
                 if c.period_duration_days),
                5,
            )
            estimated_period_days = {
                current.estimated_next_period.date + timedelta(days=offset)
                for offset in range(max(1, min(typical_duration, 10)))
            }

        fertile_start = current.estimated_fertile_window.start if current.estimated_fertile_window else None
        fertile_end = current.estimated_fertile_window.end if current.estimated_fertile_window else None
        ovulation = current.estimated_ovulation.date if current.estimated_ovulation else None
        days = []
        for day_number in range(1, last_day + 1):
            day = date(year, month, day_number)
            log = logged_days.get(day)
            period_day = log is not None
            estimated_period = day in estimated_period_days and not period_day
            estimated_ovulation = day == ovulation
            estimated_fertile = bool(fertile_start and fertile_end and fertile_start <= day <= fertile_end)
            states = []
            if period_day:
                states.append("logged period")
            if estimated_period:
                states.append("estimated period")
            if estimated_ovulation:
                states.append("estimated ovulation")
            elif estimated_fertile:
                states.append("estimated fertile day")
            if day == today:
                states.append("today")
            days.append(CalendarDay(
                date=day,
                is_period_day=period_day,
                is_today=day == today,
                is_estimated_period=estimated_period,
                is_estimated_ovulation=estimated_ovulation,
                is_estimated_fertile=estimated_fertile,
                flow=log.flow if log else None,
                period_id=log.id if log else None,
                period_start=log.start_date if log else None,
                period_end=log.end_date if log else None,
                symptom_codes=sorted(symptoms.get(day, ())),
                aria_label=f"{day.strftime('%B')} {day.day}" + (f", {', '.join(states)}" if states else ""),
            ))
        return CalendarResponse(year=year, month=month, days=days)

    def list_periods(self, user_id: str) -> list[PeriodLogResponse]:
        profile = self._assert_cycle_access(user_id)
        logs = self._period_repo.list_by_profile(profile.id)
        return [PeriodLogResponse.model_validate(p) for p in logs]

    def get_period(self, user_id: str, log_id: str) -> PeriodLogResponse:
        profile = self._assert_cycle_access(user_id)
        log = self._period_repo.get_by_id_and_profile(log_id, profile.id)
        if not log:
            raise HTTPException(404, "Period log not found")
        return PeriodLogResponse.model_validate(log)


    # ------------------------------------------------------------------------
    # Write Methods
    # ------------------------------------------------------------------------

    def _lock_periods(self, profile_id: str) -> None:
        # Lock the parent even for the first log, before checking for overlap.
        self._session.query(HealthProfile.id).filter_by(id=profile_id).with_for_update().one()

    def _check_interval(self, profile_id: str, start: date, end: date | None,
                        exclude_id: str | None = None) -> None:
        if end is not None and end < start:
            raise HTTPException(422, "End date cannot be before start date.")
        query = self._session.query(PeriodLog.id).filter(
            PeriodLog.health_profile_id == profile_id,
            PeriodLog.start_date <= (end or start),
            (PeriodLog.start_date >= start) | (PeriodLog.end_date >= start),
        )
        if exclude_id is not None:
            query = query.filter(PeriodLog.id != exclude_id)
        if query.first():
            raise HTTPException(409, "These dates overlap a logged period. Review your period history.")

    def log_period(self, user_id: str, data: PeriodLogCreate) -> PeriodLogResponse:
        profile = self._assert_cycle_access(user_id)

        with transactional(self._session):
            self._lock_periods(profile.id)
            self._check_interval(profile.id, data.start_date, data.end_date)
            new_log = PeriodLog(
                id=str(uuid4()),
                health_profile_id=profile.id,
                start_date=data.start_date,
                end_date=data.end_date,
                flow=data.flow.value,
                notes=data.notes,
            )
            self._period_repo.add(new_log)
            self._rebuild_derived_data(profile.id)

        logger.info(f"User {user_id} logged a period (id={new_log.id})")
        return PeriodLogResponse.model_validate(new_log)

    def update_period(self, user_id: str, log_id: str, data: PeriodLogUpdate) -> PeriodLogResponse:
        profile = self._assert_cycle_access(user_id)

        with transactional(self._session):
            self._lock_periods(profile.id)
            log = self._period_repo.get_by_id_and_profile(log_id, profile.id)
            if not log:
                raise HTTPException(404, "Period log not found")

            if "end_date" in data.model_fields_set:
                self._check_interval(profile.id, log.start_date, data.end_date, log.id)
                log.end_date = data.end_date

            if data.flow is not None:
                log.flow = data.flow.value
            if data.notes is not None:
                log.notes = data.notes

            self._rebuild_derived_data(profile.id)

        logger.info(f"User {user_id} updated period (id={log.id})")
        return PeriodLogResponse.model_validate(log)

    def delete_period(self, user_id: str, log_id: str) -> None:
        profile = self._assert_cycle_access(user_id)

        with transactional(self._session):
            self._lock_periods(profile.id)
            log = self._period_repo.get_by_id_and_profile(log_id, profile.id)
            if not log:
                raise HTTPException(404, "Period log not found")

            self._period_repo.delete(log)
            self._rebuild_derived_data(profile.id)

        logger.info(f"User {user_id} deleted period (id={log_id})")

    # ------------------------------------------------------------------------
    # Internal Engine Orchestration
    # ------------------------------------------------------------------------

    def _rebuild_derived_data(self, health_profile_id: str) -> None:
        """Recalculate cycles and predictions after a period mutation.
        
        This MUST be called within a transactional context.
        """
        # 1. Clear existing derived data
        self._cycle_repo.delete_all_for_profile(health_profile_id)
        self._prediction_repo.delete_all_for_profile(health_profile_id)
        self._session.flush()

        # 2. Rebuild cycles from raw period logs
        period_logs = self._period_repo.list_by_profile_asc(health_profile_id, limit=None)
        engine_logs = [
            cycle_engine.PeriodRecord(start_date=p.start_date, end_date=p.end_date)
            for p in period_logs
        ]
        
        engine_cycles = cycle_engine.rebuild_cycles_from_period_logs(engine_logs)
        
        for c in engine_cycles:
            new_cycle = MenstrualCycle(
                id=str(uuid4()),
                health_profile_id=health_profile_id,
                cycle_start_date=c.cycle_start_date,
                cycle_end_date=c.cycle_end_date,
                cycle_length_days=str(c.cycle_length_days) if c.cycle_length_days else None,
                period_duration_days=str(c.period_duration_days) if c.period_duration_days else None,
                is_complete=c.is_complete,
            )
            self._cycle_repo.add(new_cycle)
        
        self._session.flush()

        # 3. We do not write predictions to DB in Phase 2, we just return them via API dynamically.
        # But if we did want to persist them (as requested by models), we'd call build_current_cycle_summary here
        # and store the predictions. For now, the CurrentCycleResponse dynamic rebuild is sufficient.
