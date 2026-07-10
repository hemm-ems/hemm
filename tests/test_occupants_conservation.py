"""US5 — deterministic, energy-conserving occupants sim.

FR-024: interventions conserve appliance energy and internal gains and never drop a
past-horizon event silently. FR-025: unknown `when` guards and comfort-override zones
raise a structured error instead of defaulting to True / rooms[0].
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hemm_core.sim.occupants import apply_interventions
from hemm_core.sim.occupants.interventions import ComfortOverride
from hemm_core.sim.occupants.synthetic import generate_synthetic_profile
from hemm_core.sim.runner import SimRunner, _matches_when


def _sum(profile: object, attr: str) -> float:
    return sum(getattr(slot, attr) for slot in profile.slots)  # type: ignore[attr-defined]


@pytest.mark.unit
def test_shift_load_conserves_energy_and_gains() -> None:
    start = datetime(2026, 1, 15, tzinfo=UTC)
    profile = generate_synthetic_profile(archetype="family4", seed=17, start=start, hours=24)
    before_e = _sum(profile, "electric_appliances_w")
    before_g = _sum(profile, "internal_gains_w")

    result = apply_interventions(
        profile,
        [
            {
                "id": "shift",
                "type": "shift_load",
                "appliance": "dishwasher",
                "to_window": {"earliest": "11:00", "latest": "16:00"},
            }
        ],
    )

    assert _sum(result.profile, "electric_appliances_w") == pytest.approx(before_e, abs=1e-6)
    assert _sum(result.profile, "internal_gains_w") == pytest.approx(before_g, abs=1e-6)
    # And the event actually moved.
    hours = [s.timestamp.hour for s in result.profile.slots for e in s.appliance_events if e.appliance == "dishwasher"]
    assert hours == [11]


@pytest.mark.unit
def test_shift_load_past_horizon_raises() -> None:
    """A target window outside the profile horizon fails loud, not silently dropped."""
    # Profile covers 20:00-23:45 only; the 21:00 dishwasher cannot move to 11:00.
    start = datetime(2026, 1, 15, 20, 0, tzinfo=UTC)
    profile = generate_synthetic_profile(archetype="family4", seed=17, start=start, hours=4)
    with pytest.raises(ValueError, match="outside the profile horizon"):
        apply_interventions(
            profile,
            [
                {
                    "id": "shift",
                    "type": "shift_load",
                    "appliance": "dishwasher",
                    "to_window": {"earliest": "11:00", "latest": "16:00"},
                }
            ],
        )


@pytest.mark.unit
def test_matches_when_raises_on_unknown_expression() -> None:
    assert _matches_when("presence == 0", 0) is True
    with pytest.raises(ValueError, match="Unknown comfort-override"):
        _matches_when("presence >= 1", 1)


@pytest.mark.unit
def test_comfort_override_unknown_zone_rejected() -> None:
    from hemm_core.manifest.validator import validate_manifest

    room = validate_manifest(
        {
            "type": "room",
            "device_id": "living_room",
            "name": "Living Room",
            "floor_area_m2": 30.0,
            "safe_default": {
                "script": "script.room_safe",
                "verify": {"entity": "sensor.room", "expected": ">= 18", "within_seconds": 30},
            },
        }
    )
    override = ComfortOverride(zone="ghost_zone", min_temp_c=18.0, max_temp_c=24.0, when="presence == 0")
    with pytest.raises(ValueError, match="unknown zone"):
        SimRunner()._validate_comfort_overrides([override], [room])
