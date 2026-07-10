"""US6 — the manifest is the contract.

FR-030: a non-safe_default action without a verify contract is rejected. FR-032:
find_conflicts uses real interval overlap. FR-033 is covered in test_consumers.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hemm_core.manifest.conflicts import find_conflicts
from hemm_core.manifest.constraints import ReachMinTempOnce
from hemm_core.manifest.messages import ConstraintWindow
from hemm_core.manifest.validator import ValidationError, validate_manifest

_BASE_BATTERY = {
    "type": "battery",
    "device_id": "bat1",
    "name": "Battery",
    "capacity_kwh": 10.0,
    "max_charge_kw": 5.0,
    "max_discharge_kw": 5.0,
    "safe_default": {
        "script": "script.bat_safe",
        "verify": {"entity": "sensor.bat", "expected": "== 0", "within_seconds": 30},
    },
}


@pytest.mark.unit
def test_action_without_verify_rejected() -> None:
    data = dict(_BASE_BATTERY)
    data["actions"] = {"charge_now": {"script": "script.bat_charge"}}  # no verify
    with pytest.raises(ValidationError, match="verify"):
        validate_manifest(data)


@pytest.mark.unit
def test_action_with_verify_accepted() -> None:
    data = dict(_BASE_BATTERY)
    data["actions"] = {
        "charge_now": {
            "script": "script.bat_charge",
            "verify": {"entity": "sensor.bat_power", "expected": ">= 0", "within_seconds": 30},
        }
    }
    manifest = validate_manifest(data)
    assert "charge_now" in manifest.actions


def _window(wid: str, start: datetime, deadline: datetime, penalty: float) -> ConstraintWindow:
    return ConstraintWindow(
        window_id=wid,
        device_id="d1",
        deadline=deadline,
        requirement=ReachMinTempOnce(target_temp_c=60.0),
        priority_penalty=penalty,
        created_at=start,
    )


@pytest.mark.unit
def test_find_conflicts_ignores_non_overlapping_same_device() -> None:
    t0 = datetime(2026, 5, 6, tzinfo=UTC)
    w1 = _window("w1", t0, t0 + timedelta(hours=1), 5.0)
    w2 = _window("w2", t0 + timedelta(hours=2), t0 + timedelta(hours=3), 1.0)
    assert find_conflicts([w1, w2]) == []


@pytest.mark.unit
def test_find_conflicts_flags_overlapping_same_device() -> None:
    t0 = datetime(2026, 5, 6, tzinfo=UTC)
    w1 = _window("w1", t0, t0 + timedelta(hours=2), 5.0)
    w2 = _window("w2", t0 + timedelta(hours=1), t0 + timedelta(hours=3), 1.0)
    conflicts = find_conflicts([w1, w2])
    assert len(conflicts) == 1
    assert conflicts[0][0].window_id == "w1"  # higher penalty first
