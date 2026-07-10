"""US2 — physically correct solver core.

SC-001: a battery cannot print money once round-trips lose energy (FR-001), exports
earn a feed-in tariff below the import price (FR-002) and the horizon may not end
below the starting SoC. FR-007: windows the solver cannot honour are surfaced in
diagnostics rather than dropped silently.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hemm_core.manifest.constraints import ReachMinTempOnce
from hemm_core.manifest.messages import ConstraintWindow
from hemm_core.manifest.validator import validate_manifest
from hemm_core.sim.runner import SimRunner
from hemm_core.sim.scenario import Scenario
from hemm_core.solvers.milp_central import MILPCentralSolver
from hemm_core.solvers.protocol import SolverStatus

_BATTERY = {
    "type": "battery",
    "device_id": "bat1",
    "name": "House Battery",
    "capacity_kwh": 10.0,
    "max_charge_kw": 5.0,
    "max_discharge_kw": 5.0,
    "charge_efficiency": 0.95,
    "discharge_efficiency": 0.95,
    "safe_default": {
        "script": "script.bat_safe",
        "verify": {"entity": "sensor.bat", "expected": "== 0", "within_seconds": 30},
    },
}


def _battery_scenario(feed_in_price: float) -> Scenario:
    return Scenario(
        name="battery_only",
        horizon_hours=24,
        resolution_minutes=15,
        days=7,
        manifests=[_BATTERY],
        price_params={
            "base_price": 0.30,
            "peak_price": 0.50,
            "off_peak_price": 0.15,
            "feed_in_price": feed_in_price,
        },
    )


@pytest.mark.slow
def test_sc001_battery_only_flat_feed_in_below_import_non_negative_cost() -> None:
    """SC-001: 7-day battery-only sim with feed-in below import yields total cost ≥ 0."""
    feed_in = 0.08
    solver = MILPCentralSolver(feed_in_tariff=feed_in)
    result = SimRunner(solver=solver).run(_battery_scenario(feed_in))
    assert result.success, result.error
    assert result.metrics.total_cost_eur >= -1e-6, f"battery printed money: {result.metrics.total_cost_eur:.4f} €"


@pytest.mark.slow
def test_battery_terminal_soc_not_below_initial() -> None:
    """The optimizer may not end the horizon below the starting SoC (no free drain)."""
    solver = MILPCentralSolver(feed_in_tariff=0.08)
    t0 = datetime(2026, 5, 6, tzinfo=UTC)
    prices = [(t0 + timedelta(minutes=15 * i), 0.30) for i in range(96)]
    result = solver.solve(manifests=[validate_manifest(_BATTERY)], constraint_windows=[], price_forecast=prices)
    assert result.status in (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE)
    bat_plan = next(p for p in result.plans if p.device_id == "bat1")
    net_energy = sum(s.power_kw * 0.25 for s in bat_plan.slots)  # positive = charged in, negative = drained
    assert net_energy >= -1e-6, "battery net-drained stored energy over the horizon"


@pytest.mark.unit
def test_ignored_window_unknown_device_surfaced() -> None:
    """FR-007: a window for an unknown device is recorded, not dropped silently."""
    solver = MILPCentralSolver()
    t0 = datetime(2026, 5, 6, tzinfo=UTC)
    prices = [(t0 + timedelta(minutes=15 * i), 0.30) for i in range(96)]
    cw = ConstraintWindow(
        window_id="ghost",
        device_id="does_not_exist",
        deadline=t0 + timedelta(hours=6),
        requirement=ReachMinTempOnce(target_temp_c=60.0),
    )
    result = solver.solve(manifests=[validate_manifest(_BATTERY)], constraint_windows=[cw], price_forecast=prices)
    ignored = result.diagnostics["ignored_windows"]
    assert any(w["window_id"] == "ghost" and w["reason"] == "unknown_device" for w in ignored)


@pytest.mark.unit
def test_reach_min_temp_on_water_heater_diagnosed() -> None:
    """FR-007: ReachMinTempOnce on a device with no temperature state is diagnosed."""
    water_heater = {
        "type": "water_heater",
        "device_id": "dhw",
        "name": "Tank",
        "max_power_kw": 3.0,
        "volume_liters": 200,
        "standby_loss_w": 45,
        "safe_default": {
            "script": "script.dhw_safe",
            "verify": {"entity": "sensor.dhw", "expected": "== off", "within_seconds": 30},
        },
    }
    solver = MILPCentralSolver()
    t0 = datetime(2026, 5, 6, tzinfo=UTC)
    prices = [(t0 + timedelta(minutes=15 * i), 0.30) for i in range(96)]
    cw = ConstraintWindow(
        window_id="legionella",
        device_id="dhw",
        deadline=t0 + timedelta(hours=12),
        requirement=ReachMinTempOnce(target_temp_c=60.0),
    )
    result = solver.solve(manifests=[validate_manifest(water_heater)], constraint_windows=[cw], price_forecast=prices)
    ignored = result.diagnostics["ignored_windows"]
    assert any(w["window_id"] == "legionella" and w["reason"] == "unmodeled_temperature" for w in ignored)
