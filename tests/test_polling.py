"""Standalone tests for home selection and poll targets.

Runs with plain Python (no pytest, no Home Assistant):

    python tests/test_polling.py
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(
    0,
    str(
        pathlib.Path(__file__).resolve().parents[1]
        / "custom_components"
        / "sunday_light"
    ),
)

from models import SundayHome, SundayLampInfo  # noqa: E402
from polling import homes_option, poll_targets, select_homes  # noqa: E402

HOMES = [
    SundayHome(home_id="home_a", name="Flat", role="owner"),
    SundayHome(home_id="home_b", name="Office", role="admin"),
    SundayHome(home_id="home_c", name="Studio", role="guest"),
]


def _lamp(lamp_id: str, room_id: str | None, home_id: str = "home_a") -> SundayLampInfo:
    return SundayLampInfo(lamp_id=lamp_id, home_id=home_id, name=lamp_id, room_id=room_id)


def test_no_saved_choice_uses_every_home() -> None:
    assert select_homes(HOMES, None) == HOMES


def test_saved_choice_keeps_only_those_homes() -> None:
    assert [h.home_id for h in select_homes(HOMES, ["home_b"])] == ["home_b"]


def test_saved_choice_ignores_homes_no_longer_on_the_account() -> None:
    picked = select_homes(HOMES, ["home_c", "home_gone"])
    assert [h.home_id for h in picked] == ["home_c"]


def test_saved_choice_of_only_missing_homes_uses_none() -> None:
    assert select_homes(HOMES, ["home_gone"]) == []


def test_choosing_every_home_saves_nothing() -> None:
    ids = [h.home_id for h in HOMES]
    assert homes_option(ids, ids) is None
    assert homes_option(reversed(ids), ids) is None


def test_choosing_some_homes_saves_them_in_account_order() -> None:
    ids = [h.home_id for h in HOMES]
    assert homes_option(["home_c", "home_a"], ids) == ["home_a", "home_c"]


def test_choosing_drops_ids_not_on_the_account() -> None:
    ids = [h.home_id for h in HOMES]
    assert homes_option(["home_b", "home_gone"], ids) == ["home_b"]


def test_room_is_polled_once_when_any_lamp_is_enabled() -> None:
    lamps = [_lamp("L1", "room_1"), _lamp("L2", "room_1"), _lamp("L3", "room_2")]
    rooms, roomless = poll_targets(lamps, lambda lamp_id: lamp_id == "L1")
    assert rooms == ["room_1", "room_2"]
    assert roomless == []


def test_room_with_every_lamp_disabled_is_not_polled() -> None:
    lamps = [_lamp("L1", "room_1"), _lamp("L2", "room_1"), _lamp("L3", "room_2")]
    rooms, roomless = poll_targets(lamps, lambda lamp_id: lamp_id in ("L1", "L2"))
    assert rooms == ["room_2"]
    assert roomless == []


def test_roomless_lamp_is_polled_on_its_own_unless_disabled() -> None:
    lamps = [_lamp("L1", None), _lamp("L2", None), _lamp("L3", "room_1")]
    rooms, roomless = poll_targets(lamps, lambda lamp_id: lamp_id == "L2")
    assert rooms == ["room_1"]
    assert roomless == ["L1"]


def test_everything_disabled_polls_nothing() -> None:
    lamps = [_lamp("L1", "room_1"), _lamp("L2", None)]
    assert poll_targets(lamps, lambda lamp_id: True) == ([], [])


def test_no_lamps_polls_nothing() -> None:
    assert poll_targets([], lambda lamp_id: False) == ([], [])


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"{len(tests)} tests passed")


if __name__ == "__main__":
    main()
