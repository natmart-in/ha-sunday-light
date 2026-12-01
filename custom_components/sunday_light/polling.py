"""Which homes to use and which rooms to poll.

Self-contained (no Home Assistant or package-relative imports) so it can be
unit-tested with plain Python, like models.py.

Every state request is a cloud call, so the integration asks only for what
Home Assistant is using: the homes picked in the options, and within them the
rooms that hold at least one light that is not disabled.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol, TypeVar


class _Home(Protocol):
    home_id: str


class _Lamp(Protocol):
    lamp_id: str
    room_id: str | None


HomeT = TypeVar("HomeT", bound=_Home)


def select_homes(
    homes: Iterable[HomeT], selected_ids: Iterable[str] | None
) -> list[HomeT]:
    """Homes to use. ``None`` means no choice was saved: use every home,
    including ones added to the account later."""
    homes = list(homes)
    if selected_ids is None:
        return homes
    wanted = set(selected_ids)
    return [home for home in homes if home.home_id in wanted]


def homes_option(
    chosen_ids: Iterable[str], all_ids: Iterable[str]
) -> list[str] | None:
    """Value to save for the homes option. Choosing every home saves nothing,
    so a home added later is picked up without a visit to the options."""
    all_ids = list(all_ids)
    chosen = set(chosen_ids)
    kept = [home_id for home_id in all_ids if home_id in chosen]
    if len(kept) == len(all_ids):
        return None
    return kept


def poll_targets(
    lamps: Iterable[_Lamp], is_disabled: Callable[[str], bool]
) -> tuple[list[str], list[str]]:
    """Rooms and room-less lamps to read this tick.

    A room is read (one bulk request) when any of its lamps is not disabled;
    a lamp with no room is read on its own unless it is disabled. Returns
    ``(room_ids, lamp_ids)``, each sorted.
    """
    room_ids: set[str] = set()
    lamp_ids: set[str] = set()
    for lamp in lamps:
        if is_disabled(lamp.lamp_id):
            continue
        if lamp.room_id:
            room_ids.add(lamp.room_id)
        else:
            lamp_ids.add(lamp.lamp_id)
    return sorted(room_ids), sorted(lamp_ids)
