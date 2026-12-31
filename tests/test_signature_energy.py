from app.models.energy_log import EnergyLog
from app.services.longitudinal.trend_engine import WellnessTrendEngine


def test_energy_trend_uses_logged_levels():
    current = [EnergyLog(energy_level=value) for value in ("LOW", "MEDIUM", "VERY_HIGH")]
    previous = [EnergyLog(energy_level="1"), EnergyLog(energy_level="UNKNOWN")]
    trend = WellnessTrendEngine.analyze_energy_trend(current, previous)
    assert trend.current_value == 3.33
    assert trend.previous_value == 1
    assert WellnessTrendEngine.analyze_energy_trend([], []).current_value is None
