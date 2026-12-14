"""Schedule suggestions from a room's occupancy history.

Compares when a room is really used with the blocks of its schedule and proposes
changes: a block that ends long after everybody left, one that starts before
anybody arrives, a regular pause in the middle, or time the room is used while
the schedule is already at eco.

Everything here is pure: history rows and schedule blocks in, suggestions out.

How a day is read
    The history is cut into 15 minute slots. A slot counts as occupied when the
    sensors were on for at least half of its samples, and only as part of a run
    of two slots: a pet crossing the room or somebody fetching a glass of water
    gives short pulses that never fill a slot. Pauses of up to an hour between
    two occupied runs count as used, the room would not cool down usefully.

How a suggestion is made
    Weekdays with the same blocks are pooled. For every slot the share of days
    the room was in use is compared with the schedule: a heated slot used on
    fewer than 20 % of the days is proposed for removal, an unheated slot used
    on at least 80 % of the days is proposed as heated. "We leave at 21:30 nine
    days out of ten" therefore moves the end of the block to 21:30, in either
    direction.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise

from ..const import TARGET_REASON_AWAY, TARGET_REASON_VACATION

SLOT_MINUTES = 15
SLOTS_PER_DAY = 24 * 60 // SLOT_MINUTES
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

LOOKBACK_DAYS = 56
# Days with data a slot needs before anything is proposed for it
MIN_DAYS = 10
# Days of the same weekday each room needs before that weekday is judged on its own; until
# then weekdays with the same blocks are pooled. Weekdays that come to the same suggestion
# are shown together again.
MIN_DAYS_PER_WEEKDAY = 5
# A slot is occupied when the sensors were on for this share of its samples
OCCUPIED_SHARE = 0.5
# Occupied slots count in runs of at least this many (30 min)
MIN_RUN_SLOTS = 2
# Pauses up to this long between two occupied runs count as used (60 min)
FILL_GAP_SLOTS = 4
# Heated slots used on fewer days than this are proposed for removal ...
DROP_BELOW_SHARE = 0.2
# ... unheated slots used on at least this share of the days as heated
ADD_FROM_SHARE = 0.8
# Smallest change worth a suggestion: at the edge of a block, and in its middle. A pause must be
# longer than the gaps that count as used, or it would ask to stop heating for a gap the room
# itself counts as in use.
MIN_EDGE_SLOTS = 2
MIN_PAUSE_SLOTS = FILL_GAP_SLOTS + 1
# A piece of a block left between two removals (or between a removal and the block's edge) must be
# at least this long: a short piece of heating between two pauses only warms the room up to let it
# cool down again. The smaller of the removals around such a piece is dropped.
MIN_PIECE_SLOTS = 4
# Inertia: the end of a block moves earlier by the time the room keeps within this much of
# the block's temperature without heating, at most by MAX_COAST_MINUTES.
COAST_DROP_K = 0.5
MAX_COAST_MINUTES = 60

# How long a room stays warm after heating stops at the end of a block: weekday and the
# minute the room is still used until in, minutes out (0: nothing known).
CoastMinutes = Callable[[str, int], int]

KIND_SHORTEN_END = "shorten_end"
KIND_SHORTEN_START = "shorten_start"
KIND_REMOVE_BLOCK = "remove_block"
KIND_PAUSE = "pause"
KIND_EXTEND_END = "extend_end"
KIND_EXTEND_START = "extend_start"
KIND_ADD_BLOCK = "add_block"

_NOT_AT_HOME = (TARGET_REASON_AWAY, TARGET_REASON_VACATION)


@dataclass(frozen=True)
class Suggestion:
    """One proposed change: heat (or stop heating) from start to end on these weekdays."""

    kind: str
    weekdays: tuple[str, ...]
    start_min: int
    end_min: int
    days: int
    share: float
    # With the room's inertia: when the room is still used up to this minute but the
    # model says it stays warm enough without heating, the end moves earlier. None: not
    # moved for inertia.
    warm_until_min: int | None = None

    @property
    def saves(self) -> bool:
        """True when the change removes heated time."""
        return self.kind in (KIND_SHORTEN_END, KIND_SHORTEN_START, KIND_REMOVE_BLOCK, KIND_PAUSE)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "weekdays": list(self.weekdays),
            "from": _clock(self.start_min),
            "to": _clock(self.end_min),
            "days": self.days,
            "share": round(self.share, 2),
            "minutes_per_week": (self.end_min - self.start_min) * len(self.weekdays) * (-1 if self.saves else 1),
            "warm_until": None if self.warm_until_min is None else _clock(self.warm_until_min),
        }


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


def _minutes(raw: object) -> int:
    """Minutes since midnight of a block boundary (time object or "HH:MM:SS"; 24:00 is 1440)."""
    if hasattr(raw, "hour"):
        return int(raw.hour) * 60 + int(raw.minute)  # type: ignore[attr-defined]
    parts = str(raw).split(":")
    return int(parts[0]) * 60 + int(parts[1])


def heated_slots(schedule_blocks: dict, weekday: str) -> tuple[bool, ...]:
    """Which slots of a weekday lie inside a block. A slot counts when the block covers its start."""
    slots = [False] * SLOTS_PER_DAY
    for block in schedule_blocks.get(weekday, []):
        start = _minutes(block.get("from", "00:00:00"))
        end = _minutes(block.get("to", "00:00:00")) or 24 * 60
        for slot in range(-(-start // SLOT_MINUTES), min(-(-end // SLOT_MINUTES), SLOTS_PER_DAY)):
            slots[slot] = True
    return tuple(slots)


def occupancy_slots(
    rows: Iterable[dict],
    to_local: Callable[[float], datetime],
    schedule_entity_id: str | None = None,
    only_tagged: bool = False,
    aliases: Collection[str] = (),
) -> dict[date, list[bool | None]]:
    """Occupied / empty / unknown per slot and local day.

    Reads ``occupied``, which is empty while the room had no occupancy sensor or
    none answered: such times are unknown, not "empty".

    Unknown (None): no samples, nobody home or on vacation (the schedule did not
    apply), or, with ``schedule_entity_id``, another schedule was active. Rows
    from before the history recorded the active schedule carry none: they count
    unless ``only_tagged`` (a room with several schedules cannot tell them apart).
    ``aliases``: schedules this one was copied from; their rows count as its own.
    """
    own = {schedule_entity_id, *aliases}
    samples: dict[tuple[date, int], list[float]] = {}
    excluded: set[tuple[date, int]] = set()
    for row in rows:
        try:
            ts = float(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        local = to_local(ts)
        key = (local.date(), (local.hour * 60 + local.minute) // SLOT_MINUTES)
        active = row.get("schedule") or ""
        other_schedule = bool(schedule_entity_id) and (active not in own if active else only_tagged)
        if row.get("target_reason") in _NOT_AT_HOME or other_schedule:
            excluded.add(key)
            continue
        try:
            value = float(row.get("occupied", ""))
        except (TypeError, ValueError):
            continue
        samples.setdefault(key, []).append(value)

    days: dict[date, list[bool | None]] = {}
    for (day, slot), values in samples.items():
        if (day, slot) in excluded:
            continue
        days.setdefault(day, [None] * SLOTS_PER_DAY)[slot] = sum(values) / len(values) >= OCCUPIED_SHARE
    return days


def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    runs = []
    i = 0
    while i < len(flags):
        if not flags[i]:
            i += 1
            continue
        j = i
        while j < len(flags) and flags[j]:
            j += 1
        runs.append((i, j))
        i = j
    return runs


def used_slots(days: dict[date, list[bool | None]]) -> dict[date, list[bool | None]]:
    """Per day, the slots the room was in use: occupied runs, with short pauses between them.

    Runs and pauses continue across midnight.
    """
    if not days:
        return {}
    first, last = min(days), max(days)
    span = (last - first).days + 1
    line: list[bool | None] = []
    for i in range(span):
        line.extend(days.get(first + timedelta(days=i), [None] * SLOTS_PER_DAY))

    n = len(line)
    in_run = [False] * n
    for start, end in _runs([bool(v) for v in line]):
        if end - start >= MIN_RUN_SLOTS:
            in_run[start:end] = [True] * (end - start)

    used: list[bool | None] = [None if line[k] is None else in_run[k] for k in range(n)]
    runs = _runs(in_run)
    for (_, gap_start), (gap_end, _) in pairwise(runs):
        if gap_end - gap_start <= FILL_GAP_SLOTS and None not in line[gap_start:gap_end]:
            used[gap_start:gap_end] = [True] * (gap_end - gap_start)

    return {
        first + timedelta(days=d): used[d * SLOTS_PER_DAY : (d + 1) * SLOTS_PER_DAY]
        for d in range(span)
        if first + timedelta(days=d) in days
    }


def _without_short_pieces(heated: tuple[bool, ...], removals: list[Suggestion]) -> list[Suggestion]:
    """The removals without those that would leave a piece of a block shorter than MIN_PIECE_SLOTS.

    With every removal applied, a heated piece shorter than that which touches a removal costs
    a warm-up for little use: the smallest removal next to it is dropped, until none is left.
    A block that was short to begin with is left alone.
    """
    kept = sorted(removals, key=lambda s: s.start_min)
    while True:
        left = list(heated)
        for s in kept:
            left[s.start_min // SLOT_MINUTES : s.end_min // SLOT_MINUTES] = [False] * (
                (s.end_min - s.start_min) // SLOT_MINUTES
            )
        culprit = None
        for start, end in _runs(left):
            if end - start >= MIN_PIECE_SLOTS:
                continue
            around = [s for s in kept if s.end_min == start * SLOT_MINUTES or s.start_min == end * SLOT_MINUTES]
            if around:
                culprit = min(around, key=lambda s: s.end_min - s.start_min)
                break
        if culprit is None:
            return kept
        kept.remove(culprit)


def _with_inertia(
    weekdays: tuple[str, ...],
    heated: tuple[bool, ...],
    suggestions: list[Suggestion],
    make: Callable[[str, int, int], Suggestion],
    coast: CoastMinutes,
    used: list[bool],
    known: list[bool],
) -> list[Suggestion]:
    """Moves the end of every block earlier by the time the room stays warm without heating.

    The end the room's use asks for (the block's own, or the one an extension or a shortening
    suggests) becomes that minus ``coast``, in whole slots, never leaving less than
    MIN_PIECE_SLOTS of the block. A block that goes on past midnight into the next day's has
    no end here, unless its start at midnight is moved too.

    The room's use goes on past that end through the unheated slots that follow and are in
    ``used`` (in use, though not enough to suggest heating them): otherwise, once a suggestion
    is applied, the end it leaves would look like the end of the room's use and move earlier
    again at every analysis. An end whose last slot has too few days to tell whether the room
    is used there stays where it is: without data the block's own end says nothing about the
    room's use.
    """
    out = list(suggestions)
    for start, end in _runs(list(heated)):
        goes_on = heated[0] and not any(
            s.kind in (KIND_SHORTEN_START, KIND_REMOVE_BLOCK) and s.start_min == 0 for s in out
        )
        if end == SLOTS_PER_DAY and goes_on:
            continue
        if any(s.kind == KIND_REMOVE_BLOCK and s.start_min == start * SLOT_MINUTES for s in out):
            continue
        own = next(
            (
                s
                for s in out
                if (s.kind == KIND_EXTEND_END and s.start_min == end * SLOT_MINUTES)
                or (s.kind == KIND_SHORTEN_END and s.end_min == end * SLOT_MINUTES)
            ),
            None,
        )
        used_until = (
            end
            if own is None
            else own.end_min // SLOT_MINUTES
            if own.kind == KIND_EXTEND_END
            else own.start_min // SLOT_MINUTES
        )
        if used_until >= end:
            while used_until < SLOTS_PER_DAY and not heated[used_until] and used[used_until]:
                used_until += 1
        if not known[used_until - 1]:
            continue
        lead = min(coast(weekdays[0], used_until * SLOT_MINUTES), MAX_COAST_MINUTES) // SLOT_MINUTES
        first_kept = next(
            (s for s in out if s.kind == KIND_SHORTEN_START and s.start_min == start * SLOT_MINUTES), None
        )
        block_start = start if first_kept is None else first_kept.end_min // SLOT_MINUTES
        new_end = max(used_until - lead, block_start + MIN_PIECE_SLOTS)
        if new_end >= used_until:
            continue
        if own is not None:
            out.remove(own)
        if new_end > end:
            moved = make(KIND_EXTEND_END, end, new_end)
        elif new_end < end:
            moved = make(KIND_SHORTEN_END, new_end, end)
        else:
            continue
        out.append(
            Suggestion(
                kind=moved.kind,
                weekdays=moved.weekdays,
                start_min=moved.start_min,
                end_min=moved.end_min,
                days=moved.days if own is None else own.days,
                share=moved.share if own is None else own.share,
                warm_until_min=used_until * SLOT_MINUTES,
            )
        )
    return out


def _suggest_for_group(
    weekdays: tuple[str, ...],
    heated: tuple[bool, ...],
    rooms: list[list[list[bool | None]]],
    coast: CoastMinutes | None = None,
    min_days: int = MIN_DAYS,
) -> list[Suggestion]:
    """Suggestions for weekdays with the same blocks, from the days of every room on the schedule.

    A slot changes only when all rooms with enough days agree: empty in each of them, or in
    use in each of them. A room without enough days for a slot has no say there.
    """
    counts: list[int] = []
    shares: list[float | None] = []
    drop: list[bool] = []
    add: list[bool] = []
    used: list[bool] = []
    enough: list[bool] = []
    for s in range(SLOTS_PER_DAY):
        known = []
        for days in rooms:
            n = sum(1 for day in days if day[s] is not None)
            if n >= min_days:
                known.append((n, sum(1 for day in days if day[s]) / n))
        counts.append(min((n for n, _ in known), default=0))
        room_shares = [share for _, share in known]
        drop.append(heated[s] and bool(known) and max(room_shares) < DROP_BELOW_SHARE)
        add.append(not heated[s] and bool(known) and min(room_shares) >= ADD_FROM_SHARE)
        # In use as much as a heated slot that is kept: by at least one room
        used.append(bool(known) and max(room_shares) >= DROP_BELOW_SHARE)
        enough.append(bool(known))
        # The room that agrees least: the fullest one for a removal, the emptiest for an addition
        shares.append(None if not known else max(room_shares) if heated[s] else min(room_shares))

    def make(kind: str, start: int, end: int) -> Suggestion:
        known = [shares[s] for s in range(start, end)]
        return Suggestion(
            kind=kind,
            weekdays=weekdays,
            start_min=start * SLOT_MINUTES,
            end_min=end * SLOT_MINUTES,
            days=min(counts[start:end]),
            share=sum(v for v in known if v is not None) / len(known),
        )

    out: list[Suggestion] = []
    blocks = _runs(list(heated))
    for start, end in _runs(drop):
        block = next(b for b in blocks if b[0] <= start and end <= b[1])
        at_start, at_end = start == block[0], end == block[1]
        if at_start and at_end:
            out.append(make(KIND_REMOVE_BLOCK, start, end))
        elif at_start or at_end:
            if end - start >= MIN_EDGE_SLOTS:
                out.append(make(KIND_SHORTEN_START if at_start else KIND_SHORTEN_END, start, end))
        elif end - start >= MIN_PAUSE_SLOTS:
            out.append(make(KIND_PAUSE, start, end))
    out = _without_short_pieces(heated, out)
    for start, end in _runs(add):
        if end - start < MIN_EDGE_SLOTS:
            continue
        after_block = start > 0 and heated[start - 1]
        before_block = end < SLOTS_PER_DAY and heated[end]
        kind = KIND_EXTEND_END if after_block else KIND_EXTEND_START if before_block else KIND_ADD_BLOCK
        out.append(make(kind, start, end))
    if coast is not None:
        out = _with_inertia(weekdays, heated, out, make, coast, used, enough)
    return sorted(out, key=lambda s: s.start_min)


def usage_days(
    rows: Iterable[dict],
    to_local: Callable[[float], datetime],
    today: date,
    schedule_entity_id: str | None = None,
    only_tagged: bool = False,
    aliases: Collection[str] = (),
) -> dict[date, list[bool | None]]:
    """The days a room's history says something about one schedule, with the slots it was in use.

    ``today`` is left out (it is not over yet), as is everything older than
    ``LOOKBACK_DAYS``. Pass ``schedule_entity_id`` and ``only_tagged`` for a room
    with several schedules: only rows recorded under this schedule count.
    """
    first_day = today - timedelta(days=LOOKBACK_DAYS)
    slots = occupancy_slots(rows, to_local, schedule_entity_id, only_tagged, aliases)
    return {day: used for day, used in used_slots(slots).items() if first_day <= day < today}


def suggest_from_days(
    rooms_days: list[dict[date, list[bool | None]]],
    schedule_blocks: dict,
    coast: CoastMinutes | None = None,
) -> list[Suggestion]:
    """Suggestions for a schedule from the days of the rooms that use it (``usage_days`` of each).

    With several rooms only what all of them agree on is suggested. Weekdays with the same
    blocks are judged one by one once every room has MIN_DAYS_PER_WEEKDAY of each (those that
    come to the same change are merged), pooled before. ``coast``: how long the
    rooms stay warm after a block ends (the shortest of them); None leaves the ends where the
    use puts them.
    """
    groups: dict[tuple[bool, ...], list[str]] = {}
    for weekday in WEEKDAYS:
        groups.setdefault(heated_slots(schedule_blocks, weekday), []).append(weekday)

    def days_of(names: list[str]) -> list[list[list[bool | None]]]:
        return [[slots for day, slots in days.items() if WEEKDAYS[day.weekday()] in names] for days in rooms_days]

    out: list[Suggestion] = []
    for heated, names in groups.items():
        per_weekday = {name: days_of([name]) for name in names}
        if len(names) > 1 and all(
            all(len(days) >= MIN_DAYS_PER_WEEKDAY for days in rooms) for rooms in per_weekday.values()
        ):
            single: list[Suggestion] = []
            for name, rooms in per_weekday.items():
                single.extend(_suggest_for_group((name,), heated, rooms, coast, MIN_DAYS_PER_WEEKDAY))
            out.extend(_merge_weekdays(single))
            continue
        rooms = [days for days in days_of(names) if len(days) >= MIN_DAYS]
        if rooms:
            out.extend(_suggest_for_group(tuple(names), heated, rooms, coast))
    return sorted(out, key=lambda s: (WEEKDAYS.index(s.weekdays[0]), s.start_min))


def _merge_weekdays(suggestions: list[Suggestion]) -> list[Suggestion]:
    """One suggestion for the weekdays that came to the same change, with their days added up."""
    same: dict[tuple, list[Suggestion]] = {}
    for s in suggestions:
        same.setdefault((s.kind, s.start_min, s.end_min, s.warm_until_min), []).append(s)
    merged = []
    for (kind, start, end, warm), group in same.items():
        days = sum(s.days for s in group)
        merged.append(
            Suggestion(
                kind=kind,
                weekdays=tuple(sorted((d for s in group for d in s.weekdays), key=WEEKDAYS.index)),
                start_min=start,
                end_min=end,
                days=days,
                share=sum(s.share * s.days for s in group) / days if days else 0.0,
                warm_until_min=warm,
            )
        )
    return merged


def suggest_schedule_changes(
    rows: Iterable[dict],
    schedule_blocks: dict,
    to_local: Callable[[float], datetime],
    today: date,
    schedule_entity_id: str | None = None,
    only_tagged: bool = False,
) -> list[Suggestion]:
    """Suggestions for one schedule from the history rows of a single room."""
    return suggest_from_days([usage_days(rows, to_local, today, schedule_entity_id, only_tagged)], schedule_blocks)
