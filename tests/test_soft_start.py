"""Standalone tests for turn-on planning and sequencing (soft start).

Runs with plain Python (no pytest, no Home Assistant):

    python tests/test_soft_start.py
"""

from __future__ import annotations

import asyncio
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

import soft_start  # noqa: E402
from models import LampState  # noqa: E402
from soft_start import (  # noqa: E402
    SOFT_START_ACK_TIMEOUT_S,
    SOFT_START_BRIGHTNESS,
    SOFT_START_FADE_MS,
    SOFT_START_POLL_S,
    LampTurnOns,
    TurnOnPlan,
    TurnOnTarget,
    async_run_turn_on,
    plan_turn_on,
)


def test_off_to_full_parks_low_then_fades_up() -> None:
    plan = plan_turn_on(
        is_on=False, target_brightness=1.0, saved_brightness=1.0, lerp_ms=250
    )
    assert plan == TurnOnPlan(
        pre_brightness=SOFT_START_BRIGHTNESS,
        power_on=True,
        brightness=1.0,
        lerp_ms=SOFT_START_FADE_MS,
    )


def test_off_without_target_restores_saved_level_softly() -> None:
    plan = plan_turn_on(
        is_on=False, target_brightness=None, saved_brightness=0.8, lerp_ms=250
    )
    assert plan.pre_brightness == SOFT_START_BRIGHTNESS
    assert plan.brightness == 0.8
    assert plan.lerp_ms == SOFT_START_FADE_MS


def test_unknown_saved_level_assumes_firmware_default() -> None:
    plan = plan_turn_on(
        is_on=None, target_brightness=None, saved_brightness=None, lerp_ms=250
    )
    assert plan.power_on is True
    assert plan.pre_brightness == SOFT_START_BRIGHTNESS
    assert plan.brightness == soft_start.FIRMWARE_DEFAULT_BRIGHTNESS


def test_low_target_powers_on_straight_to_it() -> None:
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    assert plan == TurnOnPlan(
        pre_brightness=0.02, power_on=True, brightness=None, lerp_ms=250
    )


def test_longer_requested_transition_is_kept() -> None:
    plan = plan_turn_on(
        is_on=False, target_brightness=1.0, saved_brightness=0.3, lerp_ms=10_000
    )
    assert plan.lerp_ms == 10_000


def test_already_on_is_a_plain_adjustment() -> None:
    plan = plan_turn_on(
        is_on=True, target_brightness=0.6, saved_brightness=1.0, lerp_ms=250
    )
    assert plan == TurnOnPlan(
        pre_brightness=None, power_on=False, brightness=0.6, lerp_ms=250
    )


def test_already_on_without_target_changes_nothing() -> None:
    plan = plan_turn_on(
        is_on=True, target_brightness=None, saved_brightness=1.0, lerp_ms=250
    )
    assert plan.pre_brightness is None
    assert plan.power_on is False
    assert plan.brightness is None


class FakeLamp:
    """A lamp behind its shadow, as the API sees it.

    Commands reach the lamp `lag` state reads later. Parking a level while it
    is dark is kept as the saved level and triggers the firmware's repair,
    which writes desired.is_on=false - with the level report by default, or
    one read after it (`repair_after_report`), the worst ordering.
    """

    def __init__(
        self,
        *,
        lag: int = 1,
        park_ack: bool = True,
        power_ack: bool = True,
        repair_after_report: bool = False,
        fail_on: str | None = None,
        read_errors: int = 0,
    ) -> None:
        self.calls: list[tuple] = []
        # For each level or colour command: had the lamp reported on by then?
        self.on_at_update: list[bool] = []
        self.reads = 0
        self.lag = lag
        self.park_ack = park_ack
        self.power_ack = power_ack
        self.repair_after_report = repair_after_report
        self.fail_on = fail_on
        self.read_errors = read_errors
        self.desired_on = False
        self.reported_on = False
        self.reported_brightness = 1.0
        self._pending: list[list] = []

    def _later(self, reads: int, fn) -> None:
        self._pending.append([reads, fn])

    def _repair(self) -> None:
        self.desired_on = False

    async def async_update_lamp(
        self,
        lamp_id: str,
        *,
        brightness: float | None = None,
        color_temp_k: int | None = None,
        lerp_ms: int = 250,
    ) -> None:
        self.calls.append(("update", brightness, color_temp_k, lerp_ms))
        self.on_at_update.append(self.reported_on)
        if self.fail_on == "update" and brightness != SOFT_START_BRIGHTNESS:
            raise RuntimeError("update failed")
        if brightness is not None and not self.reported_on and self.park_ack:

            def deliver() -> None:
                self.reported_brightness = brightness
                if self.repair_after_report:
                    self._later(1, self._repair)
                else:
                    self._repair()

            self._later(self.lag, deliver)

    async def async_set_power(self, lamp_id: str, is_on: bool) -> None:
        self.calls.append(("power", is_on))
        if self.fail_on == "power":
            raise RuntimeError("power failed")
        self.desired_on = is_on
        if not is_on:
            self.reported_on = False
        if self.power_ack:

            def deliver() -> None:
                if self.desired_on:
                    self.reported_on = True

            self._later(self.lag, deliver)

    async def async_get_lamp_state(self, lamp_id: str) -> LampState:
        self.reads += 1
        for item in self._pending:
            item[0] -= 1
        due = [item for item in self._pending if item[0] <= 0]
        self._pending = [item for item in self._pending if item[0] > 0]
        for _, fn in due:
            fn()
        if self.read_errors:
            self.read_errors -= 1
            raise RuntimeError("read failed")
        return LampState(
            lamp_id=lamp_id,
            is_on=self.desired_on,
            brightness=self.reported_brightness,
            color_temp_k=None,
            online=True,
            display_state="Online",
            reported_is_on=self.reported_on,
            reported_brightness=self.reported_brightness,
        )


def _run(
    plan,
    api,
    *,
    kelvin=None,
    superseded_after_sleeps=None,
    superseded_when=None,
    target=None,
    on_sleep=None,
):
    """Run a plan against a fake lamp. Returns the brightness passed to each
    on_progress call. `on_sleep(n)` runs at the nth wait, to act as a second
    caller; `superseded_when()` turns the run stale on a condition."""
    progress: list = []
    sleeps = 0

    async def sleep(seconds: float) -> None:
        nonlocal sleeps
        assert seconds == SOFT_START_POLL_S
        sleeps += 1
        if on_sleep is not None:
            on_sleep(sleeps)

    def superseded() -> bool:
        if superseded_when is not None and superseded_when():
            return True
        return (
            superseded_after_sleeps is not None and sleeps >= superseded_after_sleeps
        )

    asyncio.run(
        async_run_turn_on(
            api,
            "L1",
            plan,
            color_temp_k=kelvin,
            superseded=superseded,
            on_progress=lambda brightness, color_temp_k: progress.append(brightness),
            sleep=sleep,
            target=target,
        )
    )
    return progress


def _full_plan() -> TurnOnPlan:
    return plan_turn_on(
        is_on=False, target_brightness=1.0, saved_brightness=1.0, lerp_ms=250
    )


def test_run_soft_start_orders_park_power_then_fade() -> None:
    lamp = FakeLamp()
    progress = _run(_full_plan(), lamp, kelvin=3800)
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, 3800, 250),
        ("power", True),
        ("update", 1.0, 3800, SOFT_START_FADE_MS),
    ]
    assert progress == [SOFT_START_BRIGHTNESS, 1.0]
    assert lamp.desired_on and lamp.reported_on


def test_run_waits_for_a_slow_lamp_to_confirm_the_park() -> None:
    lamp = FakeLamp(lag=4)
    _run(_full_plan(), lamp)
    # Power-on only after the lamp reported the parked level (4 reads).
    assert lamp.calls[1] == ("power", True)
    assert lamp.calls.count(("power", True)) == 1
    assert lamp.desired_on and lamp.reported_on


def test_run_late_repair_is_undone_before_the_fade() -> None:
    # Worst ordering: the repair lands after the level report, so after our
    # power-on write. The lamp stays dark; power-on is re-sent once.
    lamp = FakeLamp(lag=2, repair_after_report=True)
    progress = _run(_full_plan(), lamp)
    assert lamp.calls.count(("power", True)) == 2
    assert lamp.calls[-1] == ("update", 1.0, None, SOFT_START_FADE_MS)
    assert progress[-1] == 1.0
    assert lamp.desired_on and lamp.reported_on


def test_run_unconfirmed_park_still_powers_on() -> None:
    lamp = FakeLamp(park_ack=False)
    _run(_full_plan(), lamp)
    assert ("power", True) in lamp.calls
    assert lamp.reads >= round(SOFT_START_ACK_TIMEOUT_S / SOFT_START_POLL_S)


def test_run_lamp_that_never_reports_on_is_not_faded_up() -> None:
    lamp = FakeLamp(power_ack=False)
    progress = _run(_full_plan(), lamp)
    assert ("power", True) in lamp.calls
    assert not any(c[0] == "update" and c[1] == 1.0 for c in lamp.calls)
    assert progress == [SOFT_START_BRIGHTNESS]


def test_run_read_errors_while_waiting_are_retried() -> None:
    lamp = FakeLamp(read_errors=2)
    progress = _run(_full_plan(), lamp)
    assert progress == [SOFT_START_BRIGHTNESS, 1.0]


def test_run_low_target_has_no_fade_step() -> None:
    lamp = FakeLamp()
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    progress = _run(plan, lamp)
    assert lamp.calls == [("update", 0.02, None, 250), ("power", True)]
    assert progress == [0.02]


def test_run_low_target_late_repair_keeps_lamp_on() -> None:
    lamp = FakeLamp(lag=2, repair_after_report=True)
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    progress = _run(plan, lamp)
    assert lamp.calls == [("update", 0.02, None, 250), ("power", True), ("power", True)]
    assert progress == [0.02]
    assert lamp.desired_on and lamp.reported_on


def test_run_already_on_colour_only_is_one_update() -> None:
    lamp = FakeLamp()
    plan = plan_turn_on(
        is_on=True, target_brightness=None, saved_brightness=0.7, lerp_ms=500
    )
    progress = _run(plan, lamp, kelvin=4000)
    assert lamp.calls == [("update", None, 4000, 500)]
    assert lamp.reads == 0
    assert progress == [None]


def test_run_superseded_while_parking_never_powers_on() -> None:
    lamp = FakeLamp(lag=5)
    progress = _run(_full_plan(), lamp, superseded_after_sleeps=1)
    assert ("power", True) not in lamp.calls
    assert progress == []


def test_run_superseded_while_powering_on_skips_fade() -> None:
    lamp = FakeLamp(lag=2)
    progress = _run(_full_plan(), lamp, superseded_after_sleeps=3)
    assert ("power", True) in lamp.calls
    assert not any(c[0] == "update" and c[1] == 1.0 for c in lamp.calls)
    assert progress == [SOFT_START_BRIGHTNESS]


def test_run_failure_stops_and_raises() -> None:
    lamp = FakeLamp(fail_on="power")
    try:
        _run(_full_plan(), lamp)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the power failure to propagate")
    assert lamp.calls[-1] == ("power", True)
    assert not any(c[0] == "update" and c[1] == 1.0 for c in lamp.calls)


def test_run_fade_failure_leaves_lamp_at_start_level() -> None:
    lamp = FakeLamp(fail_on="update")
    try:
        _run(_full_plan(), lamp)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the fade-up failure to propagate")
    assert ("power", True) in lamp.calls
    assert lamp.calls[-1] == ("update", 1.0, None, SOFT_START_FADE_MS)


def _target_for(plan: TurnOnPlan, kelvin=None) -> TurnOnTarget:
    return TurnOnTarget(plan.brightness, kelvin, plan.lerp_ms)


def test_target_takes_later_values_until_closed() -> None:
    target = TurnOnTarget(0.4, None, 250)
    assert target.update(brightness=1.0, lerp_ms=1000) is True
    assert target.update(color_temp_k=3240) is True
    assert (target.brightness, target.color_temp_k, target.lerp_ms) == (1.0, 3240, 1000)
    # A value not given leaves the earlier one alone.
    assert target.update() is True
    assert (target.brightness, target.color_temp_k, target.lerp_ms) == (1.0, 3240, 1000)
    target.close()
    assert target.update(brightness=0.2) is False
    assert target.brightness == 1.0


def test_run_second_turn_on_during_start_is_sent_once_lamp_is_on() -> None:
    # Adaptive Lighting's pattern: Home Assistant shows the light as on as
    # soon as power is sent, and full brightness then a colour follow at once,
    # each with a 1 s transition. Sent straight away they reach a lamp that
    # is not on yet, and its repair switches it off again.
    lamp = FakeLamp(lag=3)
    plan = plan_turn_on(
        is_on=False, target_brightness=None, saved_brightness=0.3, lerp_ms=250
    )
    target = _target_for(plan)
    joined: list[bool] = []

    def second_caller(sleeps: int) -> None:
        if ("power", True) in lamp.calls and not joined:
            joined.append(target.update(brightness=1.0, lerp_ms=1000))
            joined.append(target.update(color_temp_k=3240, lerp_ms=1000))

    progress = _run(plan, lamp, target=target, on_sleep=second_caller)
    assert joined == [True, True]
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, None, 250),
        ("power", True),
        ("update", 1.0, 3240, SOFT_START_FADE_MS),
    ]
    # The only command after power-on went out with the lamp already on.
    assert lamp.on_at_update == [False, True]
    assert progress == [SOFT_START_BRIGHTNESS, 1.0]
    assert lamp.desired_on and lamp.reported_on


def test_fake_lamp_answers_a_level_before_it_is_on_with_the_off_repair() -> None:
    # What the join prevents: a level that arrives between power-on and the
    # lamp coming on is answered with the repair that sets desired back to
    # off. The real lamp goes dark on it; the fake only records the repair.
    lamp = FakeLamp(lag=3)

    async def scenario() -> None:
        await lamp.async_set_power("L1", True)
        await lamp.async_update_lamp("L1", brightness=1.0, lerp_ms=1000)
        for _ in range(6):
            await lamp.async_get_lamp_state("L1")

    asyncio.run(scenario())
    assert lamp.desired_on is False


def test_run_second_turn_on_raises_a_low_target_with_a_soft_fade() -> None:
    lamp = FakeLamp(lag=2)
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    target = _target_for(plan)

    def second_caller(sleeps: int) -> None:
        if ("power", True) in lamp.calls:
            target.update(brightness=1.0, lerp_ms=1000)

    progress = _run(plan, lamp, target=target, on_sleep=second_caller)
    assert lamp.calls == [
        ("update", 0.02, None, 250),
        ("power", True),
        ("update", 1.0, None, SOFT_START_FADE_MS),
    ]
    assert lamp.on_at_update == [False, True]
    assert progress == [0.02, 1.0]


def test_run_second_turn_on_with_only_a_colour_sends_just_the_colour() -> None:
    lamp = FakeLamp(lag=2)
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    target = _target_for(plan, kelvin=3000)

    def second_caller(sleeps: int) -> None:
        if ("power", True) in lamp.calls:
            target.update(color_temp_k=4000, lerp_ms=1000)

    _run(plan, lamp, kelvin=3000, target=target, on_sleep=second_caller)
    assert lamp.calls == [
        ("update", 0.02, 3000, 250),
        ("power", True),
        ("update", None, 4000, 1000),
    ]
    assert lamp.on_at_update == [False, True]


def test_run_second_turn_on_before_power_on_is_carried_too() -> None:
    lamp = FakeLamp(lag=4)
    plan = _full_plan()
    target = _target_for(plan)

    def second_caller(sleeps: int) -> None:
        if sleeps == 1:
            assert ("power", True) not in lamp.calls
            target.update(brightness=0.5, color_temp_k=3500)

    _run(plan, lamp, target=target, on_sleep=second_caller)
    assert lamp.calls[-1] == ("update", 0.5, 3500, SOFT_START_FADE_MS)
    assert lamp.on_at_update[-1] is True


def test_run_closes_the_target_when_it_ends() -> None:
    for lamp in (FakeLamp(), FakeLamp(power_ack=False), FakeLamp(fail_on="power")):
        plan = _full_plan()
        target = _target_for(plan)
        try:
            _run(plan, lamp, target=target)
        except RuntimeError:
            pass
        assert target.update(brightness=0.5) is False


def test_run_turned_off_as_the_lamp_comes_on_sends_no_fade() -> None:
    # Turned off while the state read that shows the lamp on was on its way
    # back: the wait ends as "on", but the levels must not follow.
    lamp = FakeLamp(lag=2)
    progress = _run(_full_plan(), lamp, superseded_when=lambda: lamp.reported_on)
    assert ("power", True) in lamp.calls
    assert not any(c[0] == "update" and c[1] == 1.0 for c in lamp.calls)
    assert progress == [SOFT_START_BRIGHTNESS]


def test_target_colour_alone_keeps_the_fade_of_a_brightness_asked_for() -> None:
    # turn_on(brightness, transition 10 s), then a colour with a 1 s
    # transition: the brightness still takes its 10 s.
    target = TurnOnTarget(1.0, None, 10_000)
    assert target.update(color_temp_k=4000, lerp_ms=1000) is True
    assert (target.brightness, target.color_temp_k, target.lerp_ms) == (
        1.0,
        4000,
        10_000,
    )
    # A new brightness brings its own fade.
    target.update(brightness=0.5, lerp_ms=1000)
    assert target.lerp_ms == 1000
    # With no brightness asked for, the colour's fade can lengthen the fade...
    colour_only = TurnOnTarget(None, None, 250)
    colour_only.update(color_temp_k=4000, lerp_ms=1000)
    assert colour_only.lerp_ms == 1000
    # ...but not shorten it: turn_on(transition 10 s) restores the saved level
    # over 10 s, whatever fade a colour brings while the lamp is starting.
    restore = TurnOnTarget(None, None, 10_000)
    restore.update(color_temp_k=4000, lerp_ms=1000)
    assert restore.lerp_ms == 10_000


def test_run_second_turn_on_asking_for_the_start_level_sends_no_level() -> None:
    lamp = FakeLamp(lag=2)
    plan = plan_turn_on(
        is_on=False, target_brightness=0.02, saved_brightness=1.0, lerp_ms=250
    )
    target = _target_for(plan)

    def second_caller(sleeps: int) -> None:
        if ("power", True) in lamp.calls:
            target.update(brightness=0.02, lerp_ms=1000)

    _run(plan, lamp, target=target, on_sleep=second_caller)
    assert lamp.calls == [("update", 0.02, None, 250), ("power", True)]


def test_run_second_turn_on_to_a_lower_level_keeps_its_own_fade() -> None:
    lamp = FakeLamp(lag=2)
    plan = _full_plan()
    target = _target_for(plan)

    def second_caller(sleeps: int) -> None:
        if ("power", True) in lamp.calls:
            target.update(brightness=0.02, lerp_ms=1000)

    _run(plan, lamp, target=target, on_sleep=second_caller)
    assert lamp.calls[-1] == ("update", 0.02, None, 1000)
    assert lamp.on_at_update[-1] is True


class OffDuringRead(FakeLamp):
    """The lamp is turned off while one of the turn-on's state reads is on its
    way back, so that read already shows the turn-off."""

    def __init__(self, *, off_at_read: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.off_at_read = off_at_read
        self.turned_off = False

    async def async_get_lamp_state(self, lamp_id: str) -> LampState:
        if self.reads + 1 == self.off_at_read:
            self.turned_off = True
            await self.async_set_power(lamp_id, False)
        return await super().async_get_lamp_state(lamp_id)

    def sent_after_off(self) -> list[tuple]:
        return self.calls[self.calls.index(("power", False)) + 1 :]


def test_run_turned_off_during_the_park_read_never_powers_on() -> None:
    # The read comes back showing the parked level, which would be the cue to
    # power on.
    lamp = OffDuringRead(off_at_read=1)
    progress = _run(_full_plan(), lamp, superseded_when=lambda: lamp.turned_off)
    assert lamp.sent_after_off() == []
    assert progress == []
    assert lamp.desired_on is False


def test_run_turned_off_during_a_power_read_is_not_taken_for_a_repair() -> None:
    # The read comes back with desired off - the same picture as a late
    # repair, which is undone by sending power-on again. Not this time.
    lamp = OffDuringRead(off_at_read=3, power_ack=False)
    _run(_full_plan(), lamp, superseded_when=lambda: lamp.turned_off)
    assert ("power", True) in lamp.calls
    assert lamp.sent_after_off() == []
    assert lamp.desired_on is False


class Shown:
    """What Home Assistant would show for the lamp."""

    def __init__(self) -> None:
        self.is_on = False
        self.brightness: float | None = None
        self.kelvin: int | None = None
        self.steps: list[tuple] = []

    def on(self, brightness: float | None, kelvin: int | None) -> None:
        self.steps.append((brightness, kelvin))
        self.is_on = True
        if brightness is not None:
            self.brightness = brightness
        if kelvin is not None:
            self.kelvin = kelvin

    def off(self) -> None:
        self.is_on = False


async def _yield(seconds: float) -> None:
    """A wait that takes no time but lets other callers run."""
    assert seconds == SOFT_START_POLL_S
    await asyncio.sleep(0)


def _view(lamp: FakeLamp, is_on: bool) -> LampState:
    """Home Assistant's own (possibly stale) view of the lamp."""
    return LampState(
        "L1", is_on, lamp.reported_brightness, None, True, "Online"
    )


def _turn_on(
    turn_ons: LampTurnOns,
    lamp: FakeLamp,
    shown: Shown,
    *,
    brightness: float | None = None,
    kelvin: int | None = None,
    transition_ms: int | None = None,
    read_state=None,
):
    """One light.turn_on call, planned from what Home Assistant shows."""

    async def fresh_state() -> LampState | None:
        return await lamp.async_get_lamp_state("L1")

    return turn_ons.async_turn_on(
        lamp,
        brightness=brightness,
        color_temp_k=kelvin,
        transition_ms=transition_ms,
        known_state=_view(lamp, shown.is_on),
        read_state=read_state or fresh_state,
        on_progress=shown.on,
        sleep=_yield,
    )


async def _until(condition, task: asyncio.Future) -> None:
    while not condition():
        assert not task.done(), "the turn-on ended before the moment under test"
        await asyncio.sleep(0)


def _new_lamp(**kwargs) -> tuple[FakeLamp, LampTurnOns, Shown]:
    lamp = FakeLamp(**kwargs)
    lamp.reported_brightness = 0.3
    return lamp, LampTurnOns("L1", default_lerp_ms=250), Shown()


def test_turn_ons_adaptive_lighting_pattern_joins_the_soft_start() -> None:
    # Home Assistant shows the light as on as soon as power is sent. Adaptive
    # Lighting then calls turn-on twice at once: full brightness, then a
    # colour, each with a 1 s transition. Both calls see the light as on.
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(lag=3)
        first = asyncio.ensure_future(_turn_on(turn_ons, lamp, shown))
        await _until(lambda: shown.is_on, first)
        assert not lamp.reported_on
        await _turn_on(turn_ons, lamp, shown, brightness=1.0, transition_ms=1000)
        await _turn_on(turn_ons, lamp, shown, kelvin=3240, transition_ms=1000)
        # Both returned having sent nothing.
        assert lamp.calls == [
            ("update", SOFT_START_BRIGHTNESS, None, 250),
            ("power", True),
        ]
        await first
        return lamp, shown

    lamp, shown = asyncio.run(scenario())
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, None, 250),
        ("power", True),
        ("update", 1.0, 3240, SOFT_START_FADE_MS),
    ]
    assert lamp.on_at_update == [False, True]
    assert lamp.desired_on and lamp.reported_on
    assert (shown.is_on, shown.brightness, shown.kelvin) == (True, 1.0, 3240)


def test_turn_ons_show_each_step_with_the_colour_sent_so_far() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(lag=2)
        first = asyncio.ensure_future(
            _turn_on(turn_ons, lamp, shown, brightness=1.0, kelvin=3000)
        )
        await _until(lambda: shown.is_on, first)
        await _turn_on(turn_ons, lamp, shown, kelvin=4000, transition_ms=1000)
        await first
        return shown

    shown = asyncio.run(scenario())
    # At power-on the lamp has the start level and the colour sent with it;
    # the joined colour shows only once it has been sent.
    assert shown.steps == [(SOFT_START_BRIGHTNESS, 3000), (1.0, 4000)]


def test_turn_ons_after_the_start_a_turn_on_sends_its_own_command() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp()
        await _turn_on(turn_ons, lamp, shown)
        lamp.calls.clear()
        await _turn_on(turn_ons, lamp, shown, brightness=0.5, transition_ms=3000)
        return lamp

    lamp = asyncio.run(scenario())
    assert lamp.calls == [("update", 0.5, None, 3000)]


def test_turn_ons_join_during_the_first_state_read() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(lag=2)
        gate = asyncio.Event()

        async def slow_read() -> LampState:
            await gate.wait()
            return await lamp.async_get_lamp_state("L1")

        first = asyncio.ensure_future(
            _turn_on(turn_ons, lamp, shown, read_state=slow_read)
        )
        await asyncio.sleep(0)  # the first call is now reading the lamp's state
        await _turn_on(turn_ons, lamp, shown, brightness=1.0, kelvin=4000)
        assert lamp.calls == []
        gate.set()
        await first
        return lamp

    lamp = asyncio.run(scenario())
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, 4000, 250),
        ("power", True),
        ("update", 1.0, 4000, SOFT_START_FADE_MS),
    ]
    assert lamp.on_at_update == [False, True]


def test_turn_ons_turn_off_stops_the_start_and_the_next_one_starts_afresh() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(lag=4)
        first = asyncio.ensure_future(_turn_on(turn_ons, lamp, shown))
        await _until(lambda: ("power", True) in lamp.calls, first)
        turn_ons.turned_off()
        await lamp.async_set_power("L1", False)
        shown.off()
        await first
        assert lamp.calls[-1] == ("power", False)
        assert shown.is_on is False
        lamp.calls.clear()
        lamp.on_at_update.clear()
        await _turn_on(turn_ons, lamp, shown, brightness=1.0)
        return lamp, shown

    lamp, shown = asyncio.run(scenario())
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, None, 250),
        ("power", True),
        ("update", 1.0, None, SOFT_START_FADE_MS),
    ]
    assert lamp.on_at_update == [False, True]
    assert (shown.is_on, shown.brightness) == (True, 1.0)


def test_turn_ons_turn_off_while_power_on_is_in_flight_stays_shown_as_off() -> None:
    class SlowPower(FakeLamp):
        gate: asyncio.Event

        async def async_set_power(self, lamp_id: str, is_on: bool) -> None:
            if is_on:
                self.sending_power = True
                await self.gate.wait()
            await super().async_set_power(lamp_id, is_on)

    async def scenario():
        lamp = SlowPower()
        lamp.gate = asyncio.Event()
        lamp.sending_power = False
        lamp.reported_brightness = 0.3
        turn_ons, shown = LampTurnOns("L1", default_lerp_ms=250), Shown()
        first = asyncio.ensure_future(_turn_on(turn_ons, lamp, shown))
        await _until(lambda: lamp.sending_power, first)
        turn_ons.turned_off()
        shown.off()
        lamp.gate.set()
        await first
        return lamp, shown

    lamp, shown = asyncio.run(scenario())
    assert shown.is_on is False
    assert lamp.calls == [
        ("update", SOFT_START_BRIGHTNESS, None, 250),
        ("power", True),
    ]


def test_turn_ons_turn_on_during_the_final_command_is_not_lost() -> None:
    # The join window closes before the final command is sent, so a turn-on
    # that arrives while that command's reply is still on its way sends its
    # own, and that is the last one the lamp gets.
    class SlowFade(FakeLamp):
        gate: asyncio.Event
        fading = False

        async def async_update_lamp(self, lamp_id: str, **kwargs) -> None:
            await super().async_update_lamp(lamp_id, **kwargs)
            if kwargs.get("lerp_ms") == SOFT_START_FADE_MS:
                self.fading = True
                await self.gate.wait()

    async def scenario():
        lamp = SlowFade()
        lamp.gate = asyncio.Event()
        lamp.reported_brightness = 0.3
        turn_ons, shown = LampTurnOns("L1", default_lerp_ms=250), Shown()
        first = asyncio.ensure_future(_turn_on(turn_ons, lamp, shown, brightness=1.0))
        await _until(lambda: lamp.fading, first)
        await _turn_on(turn_ons, lamp, shown, brightness=0.5, transition_ms=3000)
        lamp.gate.set()
        await first
        return lamp

    lamp = asyncio.run(scenario())
    assert lamp.calls[-2:] == [
        ("update", 1.0, None, SOFT_START_FADE_MS),
        ("update", 0.5, None, 3000),
    ]


def test_turn_ons_turn_off_during_the_first_state_read_sends_nothing() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp()
        gate = asyncio.Event()

        async def slow_read() -> LampState:
            await gate.wait()
            return await lamp.async_get_lamp_state("L1")

        first = asyncio.ensure_future(
            _turn_on(turn_ons, lamp, shown, read_state=slow_read)
        )
        await asyncio.sleep(0)  # the first call is now reading the lamp's state
        turn_ons.turned_off()
        gate.set()
        await first
        return lamp, shown

    lamp, shown = asyncio.run(scenario())
    assert lamp.calls == []
    assert shown.is_on is False


def test_turn_ons_cancelled_start_does_not_swallow_the_next_turn_on() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(power_ack=False)
        first = asyncio.ensure_future(_turn_on(turn_ons, lamp, shown))
        await _until(lambda: ("power", True) in lamp.calls, first)
        # A second call has joined; then the first is cancelled mid-wait.
        await _turn_on(turn_ons, lamp, shown, brightness=1.0)
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        lamp.calls.clear()
        await _turn_on(turn_ons, lamp, shown, brightness=0.8)
        return lamp

    lamp = asyncio.run(scenario())
    # Not folded into the cancelled start: it sends its own command.
    assert lamp.calls == [("update", 0.8, None, 250)]


def test_turn_ons_failed_start_does_not_swallow_the_next_turn_on() -> None:
    async def scenario():
        lamp, turn_ons, shown = _new_lamp(fail_on="power")
        try:
            await _turn_on(turn_ons, lamp, shown)
        except RuntimeError:
            pass
        else:
            raise AssertionError("the failed power-on should be raised")
        lamp.fail_on = None
        lamp.calls.clear()
        await _turn_on(turn_ons, lamp, shown, brightness=1.0)
        return lamp

    lamp = asyncio.run(scenario())
    assert ("power", True) in lamp.calls
    assert lamp.calls[-1] == ("update", 1.0, None, SOFT_START_FADE_MS)


def test_turn_ons_lamp_already_on_elsewhere_is_adjusted_not_restarted() -> None:
    # Home Assistant's view is a poll old: the lamp was turned on from the
    # remote. The fresh read shows it on, so there is no dip to the start level.
    async def scenario():
        lamp, turn_ons, shown = _new_lamp()
        lamp.desired_on = lamp.reported_on = True
        await _turn_on(turn_ons, lamp, shown, brightness=0.6)
        return lamp

    lamp = asyncio.run(scenario())
    assert lamp.calls == [("update", 0.6, None, 250)]


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"{len(tests)} tests passed")


if __name__ == "__main__":
    main()
