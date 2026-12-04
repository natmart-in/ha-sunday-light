"""Turn-on planning and sequencing with a soft start.

Self-contained (no Home Assistant or package-relative imports) so it can be
unit-tested with plain Python, like models.py.

The lamp's power command always ramps to its saved brightness in a fixed
300 ms. From dark straight to full brightness that is a jump to ~410 W, which
can briefly drop the supply on some lamps and restart the control board
(issue #2). So when turning on from off, park the saved brightness low while
the lamp is still dark, power on to that, then fade up to the target.

Only one turn-on starts a lamp from off at a time. A second one that arrives
while the first is still starting it (Adaptive Lighting sends its brightness
and colour the moment Home Assistant shows the light as on) changes the first
one's target instead of sending its own commands. See TurnOnTarget and
LampTurnOns.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

_LOGGER = logging.getLogger(__name__)

# Level the lamp powers on to before fading up. In the affected lamp's
# history, turn-ons that powered on at a low saved level (5-94 %) and then
# faded to full over 1 s (Adaptive Lighting's fade) never restarted it.
SOFT_START_BRIGHTNESS = 0.05
# Minimum fade from the start level up to the target (ms).
SOFT_START_FADE_MS = 2000
# Parking a level while the lamp is dark makes the firmware reject it as a
# light change ("nonzero_while_off"), keep it as the saved level, and publish
# desired.is_on=false as a repair. If that repair lands after our power-on
# write it overwrites it, and the lamp switches itself off again moments
# later. Its latency varies (0.8 s seen on a healthy lamp), so rather than a
# fixed pause we poll the lamp's reported state: once it reports the parked
# level, the repair has usually landed too. One that lands later is undone by
# sending power-on again, once. After power-on we likewise wait for the lamp to
# report it is on before fading up, since a fade that arrives while it is
# still dark would be rejected the same way.
SOFT_START_POLL_S = 0.25
SOFT_START_ACK_TIMEOUT_S = 6.0
# Reported brightness is a float; treat it as the parked level within this.
_LEVEL_TOLERANCE = 0.005

# Firmware falls back to full brightness when nothing usable is saved.
FIRMWARE_DEFAULT_BRIGHTNESS = 1.0


@dataclass(frozen=True)
class TurnOnPlan:
    """Commands to send, in order."""

    pre_brightness: float | None  # set while still off, before powering on
    power_on: bool
    brightness: float | None  # final level, sent after power-on
    lerp_ms: int  # fade for the final level


@dataclass
class TurnOnTarget:
    """Where a turn-on in progress should end up.

    A level that reaches the lamp before it is on is rejected, and the lamp's
    repair for it can switch the lamp off again. So a turn-on that arrives
    while another is still starting the lamp sends nothing itself: it changes
    this target, and the running turn-on fades to it once the lamp is on.
    """

    brightness: float | None  # final level; None leaves the level as it is
    color_temp_k: int | None
    lerp_ms: int
    _open: bool = field(default=True, repr=False)

    def update(
        self,
        *,
        brightness: float | None = None,
        color_temp_k: int | None = None,
        lerp_ms: int | None = None,
    ) -> bool:
        """Fold a later turn-on into this one; only the values given change.

        The fade belongs to the brightness: one given with a colour alone
        does not replace the fade of a brightness already asked for, and
        before any brightness is asked for it can only lengthen the fade.

        False once the running turn-on has read its final values, or has
        ended. The lamp is then on (or the turn-on is over), and the caller
        sends its own command.
        """
        if not self._open:
            return False
        if lerp_ms is not None:
            if brightness is not None:
                self.lerp_ms = lerp_ms
            elif self.brightness is None:
                self.lerp_ms = max(self.lerp_ms, lerp_ms)
        if brightness is not None:
            self.brightness = brightness
        if color_temp_k is not None:
            self.color_temp_k = color_temp_k
        return True

    def close(self) -> None:
        """Stop taking later turn-ons."""
        self._open = False


def plan_turn_on(
    *,
    is_on: bool | None,
    target_brightness: float | None,
    saved_brightness: float | None,
    lerp_ms: int,
) -> TurnOnPlan:
    """Work out how to turn a lamp on (or adjust it if it is already on)."""
    if is_on:
        return TurnOnPlan(
            pre_brightness=None,
            power_on=False,
            brightness=target_brightness,
            lerp_ms=lerp_ms,
        )

    target = target_brightness
    if target is None:
        target = (
            saved_brightness
            if saved_brightness is not None
            else FIRMWARE_DEFAULT_BRIGHTNESS
        )

    if target <= SOFT_START_BRIGHTNESS:
        # Low target: power on straight to it, no fade-up needed.
        return TurnOnPlan(
            pre_brightness=target, power_on=True, brightness=None, lerp_ms=lerp_ms
        )
    return TurnOnPlan(
        pre_brightness=SOFT_START_BRIGHTNESS,
        power_on=True,
        brightness=target,
        lerp_ms=max(lerp_ms, SOFT_START_FADE_MS),
    )


class LampCommands(Protocol):
    """The API calls a turn-on needs (SundayApi satisfies this)."""

    async def async_get_lamp_state(self, lamp_id: str) -> Any: ...

    async def async_set_power(self, lamp_id: str, is_on: bool) -> None: ...

    async def async_update_lamp(
        self,
        lamp_id: str,
        *,
        brightness: float | None = ...,
        color_temp_k: int | None = ...,
        lerp_ms: int = ...,
    ) -> None: ...


async def _async_wait_for(
    api: LampCommands,
    lamp_id: str,
    done: Callable[[Any], bool],
    *,
    sleep: Callable[[float], Awaitable[Any]],
    superseded: Callable[[], bool],
    on_poll: Callable[[Any], Awaitable[None]] | None = None,
) -> bool | None:
    """Poll the lamp until `done(state)`. True when it is, False on timeout,
    None if the lamp was turned off while waiting."""
    for _ in range(round(SOFT_START_ACK_TIMEOUT_S / SOFT_START_POLL_S)):
        await sleep(SOFT_START_POLL_S)
        if superseded():
            return None
        try:
            state = await api.async_get_lamp_state(lamp_id)
        except Exception:  # noqa: BLE001 - a failed read just means poll again
            _LOGGER.debug("State read for %s failed while waiting", lamp_id)
            continue
        if superseded():
            # Turned off while that read was on its way back. Acting on it
            # now could switch the lamp on again after the turn-off.
            return None
        if state is None:
            continue
        if done(state):
            return True
        if on_poll is not None:
            await on_poll(state)
    return False


async def async_run_turn_on(
    api: LampCommands,
    lamp_id: str,
    plan: TurnOnPlan,
    *,
    color_temp_k: int | None,
    superseded: Callable[[], bool],
    on_progress: Callable[[float | None, int | None], None],
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    target: TurnOnTarget | None = None,
) -> None:
    """Send the plan's commands in order, waiting for the lamp between them.

    `color_temp_k` goes out with the start level. The final level, colour and
    fade are read from `target` only when the lamp is on, so a turn-on that
    arrived in the meantime (TurnOnTarget.update) is carried by this one's
    last command. Without a `target` the plan's own values are used.

    Stops quietly if `superseded()` turns true while waiting (the lamp was
    turned off). `on_progress(brightness, color_temp_k)` is called after each
    step that changes what the lamp shows, so callers can mirror it. A failed
    step is logged with its name and re-raised, and nothing further is sent.
    """
    if target is None:
        target = TurnOnTarget(plan.brightness, color_temp_k, plan.lerp_ms)
    parked_kelvin: int | None = None
    step = "park"
    try:
        if plan.pre_brightness is not None:
            parked = plan.pre_brightness
            parked_kelvin = color_temp_k
            await api.async_update_lamp(
                lamp_id, brightness=parked, color_temp_k=color_temp_k
            )
            if plan.power_on:
                acked = await _async_wait_for(
                    api,
                    lamp_id,
                    lambda s: s.reported_brightness is not None
                    and abs(s.reported_brightness - parked) <= _LEVEL_TOLERANCE,
                    sleep=sleep,
                    superseded=superseded,
                )
                if acked is None:
                    _LOGGER.debug("Turn-on of %s superseded before power-on", lamp_id)
                    return
                if not acked:
                    _LOGGER.warning(
                        "%s did not confirm its start level within %.0f s; "
                        "powering on anyway",
                        lamp_id,
                        SOFT_START_ACK_TIMEOUT_S,
                    )
        step = "power on"
        if plan.power_on:
            await api.async_set_power(lamp_id, True)
            on_progress(plan.pre_brightness, parked_kelvin)
            if plan.pre_brightness is not None:
                # Wait even with no fade to come: a late repair would switch
                # the lamp off again unless power-on is re-sent.
                resent = False

                async def _repair_power(state: Any) -> None:
                    # A late repair flipped desired back to off. The lamp has
                    # already confirmed the parked level, so powering on again
                    # still starts low. Once only.
                    nonlocal resent
                    if not resent and state.is_on is False:
                        resent = True
                        _LOGGER.debug("Re-sending power-on to %s", lamp_id)
                        await api.async_set_power(lamp_id, True)

                on = await _async_wait_for(
                    api,
                    lamp_id,
                    lambda s: s.reported_is_on is True and s.is_on is True,
                    sleep=sleep,
                    superseded=superseded,
                    on_poll=_repair_power,
                )
                if on is None:
                    _LOGGER.debug("Turn-on of %s superseded before fade-up", lamp_id)
                    return
                if not on:
                    # Fading up a lamp that may still be dark would be
                    # rejected and stored as its next power-on level, so stop
                    # at the start level instead.
                    _LOGGER.warning(
                        "%s did not report on within %.0f s; leaving it at the "
                        "start level",
                        lamp_id,
                        SOFT_START_ACK_TIMEOUT_S,
                    )
                    return
        step = "levels"
        if superseded():
            # Turned off while the last command was on its way.
            _LOGGER.debug("Turn-on of %s superseded before its levels", lamp_id)
            return
        # The lamp is on (or was never off). From here a later turn-on sends
        # its own command; nothing awaits between this and reading the target,
        # so none can be lost in between.
        target.close()
        brightness = target.brightness
        kelvin = target.color_temp_k
        lerp_ms = target.lerp_ms
        start = plan.pre_brightness if plan.power_on else None
        if start is not None and brightness is not None:
            if brightness == start:
                brightness = None  # a later turn-on asked for the start level
            elif brightness > start:
                # A rise from the start level stays soft, whoever asked for it.
                lerp_ms = max(lerp_ms, SOFT_START_FADE_MS)
        if brightness is not None or (kelvin is not None and kelvin != parked_kelvin):
            await api.async_update_lamp(
                lamp_id,
                brightness=brightness,
                color_temp_k=kelvin,
                lerp_ms=lerp_ms,
            )
            on_progress(brightness, kelvin)
    except Exception:
        _LOGGER.warning("Turning on %s failed at the %s step", lamp_id, step)
        raise
    finally:
        target.close()


class LampTurnOns:
    """Runs one lamp's turn-ons so that only one of them starts the lamp.

    A turn-on from off owns the lamp until the lamp is on. One that arrives in
    that time joins it (TurnOnTarget) and returns at once. `turned_off()`
    stops the one in progress, and the next turn-on starts afresh.
    """

    def __init__(self, lamp_id: str, *, default_lerp_ms: int) -> None:
        self._lamp_id = lamp_id
        self._default_lerp_ms = default_lerp_ms
        self._offs = 0  # turn-offs so far
        self._starting: TurnOnTarget | None = None

    def turned_off(self) -> None:
        """Call before sending power-off. A turn-on still waiting on the lamp
        stops, and no longer changes what is shown."""
        self._offs += 1
        if self._starting is not None:
            self._starting.close()
            self._starting = None

    async def async_turn_on(
        self,
        api: LampCommands,
        *,
        brightness: float | None,
        color_temp_k: int | None,
        transition_ms: int | None,
        known_state: Any,
        read_state: Callable[[], Awaitable[Any]],
        on_progress: Callable[[float | None, int | None], None],
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        """Turn the lamp on, or adjust it if it is already on.

        `known_state` is the caller's last view of the lamp. If that is not
        "on", `read_state()` fetches a fresh one first (None if it cannot).
        """
        # A turn-on is already starting this lamp: hand it the new level,
        # colour and fade. It sends them once the lamp is on. Sending them
        # now could reach the lamp before it is on, which switches it off.
        starting = self._starting
        if starting is not None and starting.update(
            brightness=brightness, color_temp_k=color_temp_k, lerp_ms=transition_ms
        ):
            _LOGGER.debug("Turn-on of %s joined the one in progress", self._lamp_id)
            return

        offs = self._offs
        target = TurnOnTarget(
            brightness,
            color_temp_k,
            transition_ms if transition_ms is not None else self._default_lerp_ms,
        )

        def turned_off_since() -> bool:
            return self._offs != offs

        def progress(level: float | None, kelvin: int | None) -> None:
            # After a turn-off, that is what the lamp shows.
            if not turned_off_since():
                on_progress(level, kelvin)

        state = known_state
        try:
            if state is None or not state.is_on:
                # From here until the lamp is on, later turn-ons join this one.
                self._starting = target
                # The caller's view can be a poll old. Re-read before parking,
                # so a lamp just turned on elsewhere isn't dipped to the
                # start level.
                state = await read_state() or state
                if turned_off_since():
                    return
            plan = plan_turn_on(
                is_on=state.is_on if state else None,
                target_brightness=target.brightness,
                saved_brightness=state.brightness if state else None,
                lerp_ms=target.lerp_ms,
            )
            target.brightness = plan.brightness
            target.lerp_ms = plan.lerp_ms
            # Power goes through the dedicated endpoint before levels - the
            # ordering rule the mobile app follows. The soft-start park before
            # it only sets the saved level while the lamp is dark.
            await async_run_turn_on(
                api,
                self._lamp_id,
                plan,
                color_temp_k=target.color_temp_k,
                target=target,
                superseded=turned_off_since,
                on_progress=progress,
                sleep=sleep,
            )
        finally:
            target.close()
            if self._starting is target:
                self._starting = None
