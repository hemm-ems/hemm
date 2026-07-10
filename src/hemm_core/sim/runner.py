"""Simulation runner — orchestrates multi-day optimization simulation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hemm_core.constraints import ConstraintWindowManager
from hemm_core.manifest.constraints import MinEnergyUntil
from hemm_core.manifest.messages import ConstraintWindow, PlanMessage
from hemm_core.manifest.types import RoomManifest, WaterHeaterManifest
from hemm_core.manifest.validator import validate_manifest
from hemm_core.sim.exogenous import ExogenousForecast, ExogenousSlot
from hemm_core.sim.occupants import apply_interventions, load_household_profile, validate_profile
from hemm_core.sim.occupants.interventions import ComfortOverride
from hemm_core.sim.occupants.profile import HouseholdProfile
from hemm_core.sim.occupants.validation import ResourceConflict
from hemm_core.sim.scenario import Scenario
from hemm_core.sim.synthetic import generate_price_series
from hemm_core.solvers.milp_central import MILPCentralSolver
from hemm_core.solvers.protocol import SolverResult, SolverStatus
from hemm_core.time import Clock, WallClock


@dataclass
class SimMetrics:
    """Metrics collected during simulation."""

    total_cost_eur: float = 0.0
    total_energy_kwh: float = 0.0
    plan_changes: int = 0
    constraint_violations: int = 0
    solve_times: list[float] = field(default_factory=list)
    solver_statuses: list[str] = field(default_factory=list)
    household_energy_kwh: float = 0.0
    household_cost_eur: float = 0.0
    dhw_draw_energy_kwh: float = 0.0
    peak_total_power_kw: float = 0.0
    comfort_degree_hours: float = 0.0
    applied_interventions: list[str] = field(default_factory=list)


@dataclass
class SimResult:
    """Result from a simulation run."""

    scenario_name: str
    days_simulated: int
    total_solve_time_seconds: float
    metrics: SimMetrics
    plans: list[PlanMessage] = field(default_factory=list)
    solver_results: list[SolverResult] = field(default_factory=list)
    validation_conflicts: list[ResourceConflict] = field(default_factory=list)
    success: bool = True
    error: str | None = None


class SimRunner:
    """Simulation runner for multi-day scenarios.

    Runs the solver repeatedly over a multi-day horizon,
    collecting metrics and verifying constraints.
    """

    def __init__(
        self,
        solver: Any | None = None,
        outdoor_temp_c: float = 5.0,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._clock: Clock = clock if clock is not None else WallClock()
        self._solver = solver or MILPCentralSolver(outdoor_temp_c=outdoor_temp_c, clock=self._clock)
        self._constraint_mgr = ConstraintWindowManager(clock=self._clock)

    def run(self, scenario: Scenario) -> SimResult:
        """Run a complete simulation for a scenario.

        Args:
            scenario: Scenario definition.

        Returns:
            SimResult with metrics and plans.
        """
        start_time = self._clock.monotonic()
        metrics = SimMetrics()

        # Parse and validate manifests
        try:
            manifests = self._parse_manifests(scenario.manifests)
        except Exception as e:
            return SimResult(
                scenario_name=scenario.name,
                days_simulated=0,
                total_solve_time_seconds=0.0,
                metrics=metrics,
                success=False,
                error=f"Manifest validation failed: {e}",
            )

        t0 = self._scenario_start(scenario)
        household_profile: HouseholdProfile | None = None
        intervention_windows: list[ConstraintWindow] = []
        comfort_overrides: list[ComfortOverride] = []
        if scenario.household:
            try:
                profile_hours = scenario.horizon_hours + max(0, scenario.days - 1) * 24
                household_profile = load_household_profile(
                    scenario.household,
                    base_dir=scenario.base_dir or self._cwd_base(),
                    default_start=t0,
                    horizon_hours=profile_hours,
                    resolution_minutes=scenario.resolution_minutes,
                )
                intervention_result = apply_interventions(household_profile, scenario.interventions)
                household_profile = intervention_result.profile
                intervention_windows = intervention_result.constraint_windows
                comfort_overrides = intervention_result.comfort_overrides
                metrics.applied_interventions = intervention_result.applied_ids
                self._validate_comfort_overrides(comfort_overrides, manifests)
                conflicts = validate_profile(household_profile)
                if conflicts:
                    return SimResult(
                        scenario_name=scenario.name,
                        days_simulated=0,
                        total_solve_time_seconds=0.0,
                        metrics=metrics,
                        validation_conflicts=conflicts,
                        success=False,
                        error=conflicts[0].message(),
                    )
            except Exception as e:
                return SimResult(
                    scenario_name=scenario.name,
                    days_simulated=0,
                    total_solve_time_seconds=0.0,
                    metrics=metrics,
                    success=False,
                    error=f"Household profile failed: {e}",
                )

        # Set up constraint windows
        self._constraint_mgr.clear()
        declared_ids: set[str] = set()
        for cw_data in scenario.constraint_windows:
            cw = self._build_constraint_window(cw_data, t0)
            declared_ids.add(cw.window_id)
            self._constraint_mgr.add(cw)
        for cw in intervention_windows:
            declared_ids.add(cw.window_id)
            self._constraint_mgr.add(cw)
        for cw in self._dhw_windows(household_profile, manifests, scenario):
            self._constraint_mgr.add(cw)

        # Fail loud when a scenario declares constraint windows but none are active at
        # t0 — e.g. every deadline has expired (FR-012). Otherwise the solver runs
        # unconstrained and reports a misleading green result.
        if declared_ids:
            active_ids = {w.window_id for w in self._constraint_mgr.get_active(now=t0)}
            if declared_ids.isdisjoint(active_ids):
                return SimResult(
                    scenario_name=scenario.name,
                    days_simulated=0,
                    total_solve_time_seconds=self._clock.monotonic() - start_time,
                    metrics=metrics,
                    success=False,
                    error=(
                        "No declared constraint window is active at scenario start (t0); "
                        "all windows have expired. Use deadline_offset_hours or a scenario "
                        "start anchor so windows stay active at run time."
                    ),
                )

        # Run simulation day by day
        all_plans: list[PlanMessage] = []
        all_results: list[SolverResult] = []
        previous_plans: list[PlanMessage] | None = None

        for day in range(scenario.days):
            day_start = t0 + timedelta(days=day)

            # Generate price forecast for this day
            price_forecast = generate_price_series(
                start=day_start,
                hours=scenario.horizon_hours,
                resolution_minutes=scenario.resolution_minutes,
                **self._price_params(scenario),
            )

            # Get active constraint windows
            active_windows = self._constraint_mgr.get_active(now=day_start)
            exogenous = self._exogenous_forecast(
                household_profile,
                manifests,
                start=day_start,
                scenario=scenario,
                comfort_overrides=comfort_overrides,
            )

            # Solve
            result = self._solver.solve(
                manifests=manifests,
                constraint_windows=active_windows,
                price_forecast=price_forecast,
                horizon_minutes=scenario.horizon_hours * 60,
                resolution_minutes=scenario.resolution_minutes,
                previous_plans=previous_plans,
                exogenous_forecast=exogenous,
            )

            all_results.append(result)
            metrics.solve_times.append(result.solve_time_seconds)
            metrics.solver_statuses.append(result.status.value)

            if result.status in (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE):
                all_plans.extend(result.plans)
                # Track plan changes
                if previous_plans:
                    metrics.plan_changes += 1
                previous_plans = result.plans

                # Accumulate cost over the executed window only (FR-014): on a
                # rolling horizon each day contributes just its first 24 h, so
                # overlapping look-ahead slots are not double counted.
                dt_hours = scenario.resolution_minutes / 60.0
                exec_slots = self._executed_slot_count(scenario)
                feed_in_price = scenario.price_params.get("feed_in_price")
                for i in range(exec_slots):
                    price = price_forecast[i][1] if i < len(price_forecast) else 0.30
                    feed_in = feed_in_price if feed_in_price is not None else price
                    # Net device grid exchange this slot: exports are credited at the
                    # feed-in tariff, not the import price (FR-002).
                    net_kw = sum(plan.slots[i].power_kw for plan in result.plans if i < len(plan.slots))
                    if net_kw >= 0:
                        metrics.total_cost_eur += net_kw * dt_hours * price
                    else:
                        metrics.total_cost_eur += net_kw * dt_hours * feed_in
                    for plan in result.plans:
                        if i < len(plan.slots):
                            metrics.total_energy_kwh += abs(plan.slots[i].power_kw) * dt_hours
                if exogenous is not None:
                    self._accumulate_exogenous_metrics(
                        metrics, result.plans, exogenous, price_forecast, scenario, exec_slots
                    )
            else:
                metrics.constraint_violations += 1

        total_time = self._clock.monotonic() - start_time

        return SimResult(
            scenario_name=scenario.name,
            days_simulated=scenario.days,
            total_solve_time_seconds=total_time,
            metrics=metrics,
            plans=all_plans,
            solver_results=all_results,
            success=all(r.status in (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE) for r in all_results),
        )

    def _parse_manifests(self, manifest_dicts: list[dict[str, Any]]) -> list[Any]:
        """Parse and validate manifest dictionaries."""
        manifests = []
        for data in manifest_dicts:
            manifest = validate_manifest(data)
            manifests.append(manifest)
        return manifests

    def _price_params(self, scenario: Scenario) -> dict[str, Any]:
        """Extract price generation parameters from scenario."""
        params: dict[str, Any] = {}
        if scenario.price_params:
            if "base_price" in scenario.price_params:
                params["base_price"] = scenario.price_params["base_price"]
            if "peak_price" in scenario.price_params:
                params["peak_price"] = scenario.price_params["peak_price"]
            if "off_peak_price" in scenario.price_params:
                params["off_peak_price"] = scenario.price_params["off_peak_price"]
        return params

    def _validate_comfort_overrides(self, overrides: list[ComfortOverride], manifests: list[Any]) -> None:
        """Reject comfort overrides with an unknown `when` guard or zone up front (FR-025)."""
        rooms = {m.device_id for m in manifests if isinstance(m, RoomManifest)}
        for override in overrides:
            _matches_when(override.when, 0)  # raises on an unknown expression
            if override.zone not in rooms:
                msg = f"comfort override references unknown zone '{override.zone}'; known rooms: {sorted(rooms)}"
                raise ValueError(msg)

    def _build_constraint_window(self, data: dict[str, Any], t0: datetime) -> ConstraintWindow:
        """Build a ConstraintWindow, resolving a relative deadline against t0 (FR-011).

        ``deadline_offset_hours`` is an offset from the scenario start, so a scenario
        stays valid at any wall-clock date instead of pinning an absolute deadline that
        silently expires. An absolute ``deadline`` is still accepted.
        """
        data = dict(data)
        offset = data.pop("deadline_offset_hours", None)
        if offset is not None:
            data["deadline"] = t0 + timedelta(hours=float(offset))
        if data.get("created_at") is None:
            data["created_at"] = t0
        return ConstraintWindow(**data)

    def _executed_slot_count(self, scenario: Scenario) -> int:
        """Number of slots actually executed per day (the first 24 h of the plan).

        On a rolling horizon (``horizon_hours`` > 24) only this executed window is
        realised before the next day's replan, so metrics must not count the
        overlapping look-ahead slots (FR-014).
        """
        horizon_slots = scenario.horizon_hours * 60 // scenario.resolution_minutes
        day_slots = 24 * 60 // scenario.resolution_minutes
        return min(horizon_slots, day_slots)

    def _scenario_start(self, scenario: Scenario) -> datetime:
        raw = scenario.household.get("start") if scenario.household else None
        if raw is None:
            return self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
        text = str(raw)
        if len(text) == 10:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)

    def _cwd_base(self) -> Path:
        return Path.cwd()

    def _dhw_windows(
        self,
        profile: HouseholdProfile | None,
        manifests: list[Any],
        scenario: Scenario,
    ) -> list[ConstraintWindow]:
        if profile is None:
            return []
        water_heater = next((m for m in manifests if isinstance(m, WaterHeaterManifest)), None)
        if water_heater is None:
            return []
        total = sum(slot.dhw_energy_kwh(scenario.resolution_minutes) for slot in profile.slots)
        if total <= 0.001:
            return []
        return [
            ConstraintWindow(
                window_id="occupants_dhw_draw",
                device_id=water_heater.device_id,
                deadline=profile.start + timedelta(hours=scenario.horizon_hours),
                requirement=MinEnergyUntil(min_energy_kwh=total),
                priority_penalty=4.0,
                created_at=profile.start,
            )
        ]

    def _exogenous_forecast(
        self,
        profile: HouseholdProfile | None,
        manifests: list[Any],
        *,
        start: datetime,
        scenario: Scenario,
        comfort_overrides: list[ComfortOverride],
    ) -> ExogenousForecast | None:
        if profile is None:
            return None
        n_slots = scenario.horizon_hours * 60 // scenario.resolution_minutes
        aligned = profile.align_values(start, n_slots, scenario.resolution_minutes)
        rooms = [m.device_id for m in manifests if isinstance(m, RoomManifest)]
        slots: list[ExogenousSlot] = []
        for slot in aligned:
            comfort_min: dict[str, float] = {}
            comfort_max: dict[str, float] = {}
            for room_id in rooms:
                if slot.presence > 0:
                    comfort_min[room_id] = 20.0
                    comfort_max[room_id] = 23.5
            for override in comfort_overrides:
                if _matches_when(override.when, slot.presence):
                    # No silent rooms[0] fallback (FR-025): an unknown zone is an error,
                    # already surfaced by _validate_comfort_overrides before the day loop.
                    if override.zone not in rooms:
                        msg = f"comfort override references unknown zone '{override.zone}'; rooms: {rooms}"
                        raise ValueError(msg)
                    comfort_min[override.zone] = override.min_temp_c
                    comfort_max[override.zone] = override.max_temp_c
            slots.append(
                ExogenousSlot(
                    timestamp=slot.timestamp,
                    presence=slot.presence,
                    electric_load_kw=slot.total_electric_kw(),
                    internal_gain_kw=slot.internal_gains_w / 1000.0,
                    dhw_energy_kwh=slot.dhw_energy_kwh(scenario.resolution_minutes),
                    comfort_min_c=comfort_min,
                    comfort_max_c=comfort_max,
                )
            )
        house = scenario.household or {}
        cap = house.get("main_fuse_kw") or house.get("contracted_grid_kw")
        return ExogenousForecast(slots=slots, main_fuse_kw=float(cap) if cap is not None else None)

    def _accumulate_exogenous_metrics(
        self,
        metrics: SimMetrics,
        plans: list[PlanMessage],
        exogenous: ExogenousForecast,
        price_forecast: list[tuple[datetime, float]],
        scenario: Scenario,
        exec_slots: int,
    ) -> None:
        dt_hours = scenario.resolution_minutes / 60.0
        household_energy = 0.0
        household_cost = 0.0
        dhw_energy = 0.0
        for i, slot in enumerate(exogenous.slots[:exec_slots]):
            price = price_forecast[i][1] if i < len(price_forecast) else 0.30
            household_energy += slot.electric_load_kw * dt_hours
            household_cost += slot.electric_load_kw * dt_hours * price
            dhw_energy += slot.dhw_energy_kwh
            plan_power = sum(plan.slots[i].power_kw for plan in plans if i < len(plan.slots))
            metrics.peak_total_power_kw = max(metrics.peak_total_power_kw, plan_power + slot.electric_load_kw)
        metrics.household_energy_kwh += household_energy
        metrics.household_cost_eur += household_cost
        metrics.dhw_draw_energy_kwh += dhw_energy
        metrics.total_energy_kwh += household_energy
        metrics.total_cost_eur += household_cost


_KNOWN_WHEN = {"presence==0", "presence>0"}


def _matches_when(expression: str, presence: int) -> bool:
    """Evaluate a comfort-override `when` guard.

    Raises on an unrecognised expression instead of silently defaulting to True
    (FR-025) — a scenario that mistypes a guard must fail loud, not apply the
    override unconditionally.
    """
    normalized = expression.replace(" ", "")
    if normalized == "presence==0":
        return presence == 0
    if normalized == "presence>0":
        return presence > 0
    msg = f"Unknown comfort-override 'when' expression: {expression!r}. Known: {sorted(_KNOWN_WHEN)}"
    raise ValueError(msg)
