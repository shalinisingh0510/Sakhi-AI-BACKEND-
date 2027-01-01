"""Utilities for standardized longitudinal time windows."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

TimeRange = Literal["7d", "14d", "30d", "60d", "90d", "6mo"]

def get_date_range(target_date: date, time_range: TimeRange) -> tuple[date, date]:
    """Return (start_date, end_date) for a given time window ending on target_date."""
    days = {"7d": 7, "14d": 14, "30d": 30, "60d": 60, "90d": 90, "6mo": 180}
    return target_date - timedelta(days=days.get(time_range, 30) - 1), target_date
