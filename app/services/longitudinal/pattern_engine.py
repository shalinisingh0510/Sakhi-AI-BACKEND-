"""Symptom Pattern Engine to detect recurring issues and cycle correlations."""
from __future__ import annotations

from typing import Sequence
from collections import Counter
from app.schemas.longitudinal import InsightConfidence, SymptomPattern
from app.models.symptom_log import SymptomLog
from app.models.menstrual_cycle import PeriodLog

class SymptomPatternEngine:
    
    @staticmethod
    def _get_confidence(occurrences: int, min_samples: int = 3) -> InsightConfidence:
        if occurrences < min_samples:
            return InsightConfidence.INSUFFICIENT_DATA
        if occurrences < min_samples * 2:
            return InsightConfidence.LOW
        if occurrences < min_samples * 4:
            return InsightConfidence.MEDIUM
        return InsightConfidence.HIGH

    @staticmethod
    def find_frequent_symptoms(symptoms: Sequence[SymptomLog], min_occurrences: int = 2) -> list[SymptomPattern]:
        """Identify most frequent symptoms."""
        
        # Count occurrence of each symptom code
        counts = Counter(s.symptom_code for s in symptoms)
        
        patterns = []
        for code, count in counts.items():
            if count >= min_occurrences:
                patterns.append(
                    SymptomPattern(
                        symptom_code=code,
                        occurrences=count,
                        confidence=SymptomPatternEngine._get_confidence(count, min_samples=3)
                    )
                )
                
        # Sort by most frequent
        patterns.sort(key=lambda x: x.occurrences, reverse=True)
        return patterns

    @staticmethod
    def find_cycle_correlations(
        symptoms: Sequence[SymptomLog], periods: Sequence[PeriodLog]
    ) -> list[SymptomPattern]:
        """Describe symptom starts on recorded period days, never estimated days."""
        totals = Counter(s.symptom_code for s in symptoms)
        hits = Counter()
        distinct_periods = set()
        for symptom in symptoms:
            for period in periods:
                if period.start_date <= symptom.start_date <= (period.end_date or period.start_date):
                    hits[symptom.symptom_code] += 1
                    distinct_periods.add((symptom.symptom_code, period.start_date))
                    break

        recurring = Counter(code for code, _ in distinct_periods)
        patterns = [
            SymptomPattern(
                symptom_code=code,
                occurrences=totals[code],
                confidence=SymptomPatternEngine._get_confidence(recurring[code], min_samples=2),
                cycle_correlation="Recorded period days",
                period_occurrences=count,
                periods_observed=recurring[code],
            )
            for code, count in hits.items()
            if recurring[code] >= 2 and count / totals[code] > 0.6
        ]
        return sorted(patterns, key=lambda p: p.occurrences, reverse=True)
