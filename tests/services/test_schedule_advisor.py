"""Tests for the schedule suggestions computed from the occupancy history."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from custom_components.roommind.services.schedule_advisor import (
    KIND_ADD_BLOCK,
    KIND_EXTEND_END,
    KIND_EXTEND_START,
    KIND_PAUSE,
    KIND_REMOVE_BLOCK,
    KIND_SHORTEN_END,
    KIND_SHORTEN_START,
    MIN_DAYS,
    SLOT_MINUTES,
    WEEKDAYS,
    heated_slots,
    occupancy_slots,
    suggest_from_days,
    suggest_schedule_changes,
    used_slots,
)

# A Monday; the history covers the three weeks before TODAY
FIRST = date(2026, 1, 5)
TODAY = FIRST + timedelta(days=21)
STEP_MIN = 3


def _local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def _ts(day: date, minute: int) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() + minute * 60


def _clock(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def _day_rows(day: date, *present: tuple[str, str], reason: str = "", schedule: str = "") -> list[dict]:
    """One day of history rows, occupied inside the given (from, to) clock ranges."""
    ranges = [(_clock(a), _clock(b)) for a, b in present]
    return [
        {
            "timestamp": _ts(day, minute),
            "occupied": 1.0 if any(a <= minute < b for a, b in ranges) else 0.0,
            "target_reason": reason,
            "schedule": schedule,
        }
        for minute in range(0, 24 * 60, STEP_MIN)
    ]


def _history(*present: tuple[str, str], days: int = 21, **kw) -> list[dict]:
    rows: list[dict] = []
    for i in range(days):
        rows += _day_rows(FIRST + timedelta(days=i), *present, **kw)
    return rows


def _week(*blocks: tuple[str, str], days: tuple[str, ...] = WEEKDAYS) -> dict:
    return {
        day: [{"from": f"{a}:00", "to": f"{b}:00", "data": {"temperature": 20}} for a, b in blocks]
        if day in days
        else []
        for day in WEEKDAYS
    }


def _suggest(rows: list[dict], blocks: dict, **kw) -> list[dict]:
    return [s.as_dict() for s in suggest_schedule_changes(rows, blocks, _local, TODAY, **kw)]


def test_schedule_that_matches_the_room_gets_no_suggestion():
    assert _suggest(_history(("09:00", "22:00")), _week(("09:00", "22:00"))) == []


def test_block_ending_after_everybody_left_is_shortened():
    """Block until 22:00, the room empties at 21:30 every day: end the block at 21:30."""
    (s,) = _suggest(_history(("09:00", "21:30")), _week(("09:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_SHORTEN_END, "21:30:00", "22:00:00")
    assert s["weekdays"] == list(WEEKDAYS)
    assert s["days"] == 21
    assert s["minutes_per_week"] == -30 * 7


def test_room_used_after_the_block_extends_it():
    """Block until 22:00, the room is used until midnight every day: heat until midnight."""
    (s,) = _suggest(_history(("09:00", "24:00")), _week(("09:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_EXTEND_END, "22:00:00", "24:00:00")
    assert s["minutes_per_week"] == 120 * 7


def test_nine_days_out_of_ten_are_enough():
    """Leaving at 21:30 on most days counts; the two late evenings out of 21 do not keep the block."""
    rows: list[dict] = []
    for i in range(21):
        rows += _day_rows(FIRST + timedelta(days=i), ("09:00", "22:00" if i in (3, 12) else "21:30"))
    (s,) = _suggest(rows, _week(("09:00", "22:00")))
    assert (s["kind"], s["from"]) == (KIND_SHORTEN_END, "21:30:00")


def test_habit_of_half_the_days_changes_nothing():
    """Leaving early every other day is no reason to cut, staying late every other day none to extend."""
    rows: list[dict] = []
    for i in range(21):
        rows += _day_rows(FIRST + timedelta(days=i), ("09:00", "23:00" if i % 2 else "21:00"))
    assert _suggest(rows, _week(("09:00", "22:00"))) == []


def test_block_starting_before_anybody_arrives_starts_later():
    (s,) = _suggest(_history(("08:00", "22:00")), _week(("06:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_SHORTEN_START, "06:00:00", "08:00:00")


def test_room_used_before_the_block_starts_earlier():
    (s,) = _suggest(_history(("06:00", "22:00")), _week(("07:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_EXTEND_START, "06:00:00", "07:00:00")


def test_whole_day_block_is_cut_at_both_ends():
    """A block from midnight to midnight has edges like any other."""
    first, second = _suggest(_history(("09:00", "18:00")), _week(("00:00", "24:00")))
    assert (first["kind"], first["from"], first["to"]) == (KIND_SHORTEN_START, "00:00:00", "09:00:00")
    assert (second["kind"], second["from"], second["to"]) == (KIND_SHORTEN_END, "18:00:00", "24:00:00")


def test_regular_long_pause_inside_a_block():
    (s,) = _suggest(_history(("08:00", "12:00"), ("15:00", "20:00")), _week(("08:00", "20:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_PAUSE, "12:00:00", "15:00:00")


def test_pause_of_an_hour_is_not_worth_cooling_down():
    assert _suggest(_history(("08:00", "12:00"), ("13:00", "20:00")), _week(("08:00", "20:00"))) == []


def _used_days(*used: tuple[str, str], days: int = 14) -> dict:
    """Days already read as in use (``usage_days`` output) inside the given clock ranges."""
    slots = [any(_clock(a) <= s * SLOT_MINUTES < _clock(b) for a, b in used) for s in range(24 * 60 // SLOT_MINUTES)]
    return {FIRST + timedelta(days=i): list(slots) for i in range(days)}


def test_pause_of_exactly_an_hour_is_not_suggested():
    """A pause must be longer than the gaps that count as used."""
    days = _used_days(("08:00", "12:00"), ("13:00", "20:00"))
    assert suggest_from_days([days], _week(("08:00", "20:00"))) == []


def test_pause_just_over_an_hour_is_suggested():
    days = _used_days(("08:00", "12:00"), ("13:15", "20:00"))
    (s,) = suggest_from_days([days], _week(("08:00", "20:00")))
    assert (s.kind, s.start_min, s.end_min) == (KIND_PAUSE, _clock("12:00"), _clock("13:15"))


def test_short_piece_between_two_pauses_keeps_the_larger_pause_only():
    """45 minutes of heating between two pauses: the smaller pause goes."""
    days = _used_days(("08:00", "12:00"), ("15:00", "15:45"), ("17:00", "20:00"))
    (s,) = suggest_from_days([days], _week(("08:00", "20:00")))
    assert (s.kind, s.start_min, s.end_min) == (KIND_PAUSE, _clock("12:00"), _clock("15:00"))


def test_short_piece_left_at_the_edge_of_a_block_drops_the_removal():
    """Shortening a block to its last 30 minutes leaves a piece not worth heating."""
    days = _used_days(("07:30", "08:00"), ("18:00", "22:00"))
    blocks = _week(("06:00", "08:00"), ("18:00", "22:00"))
    assert suggest_from_days([days], blocks) == []


def test_block_that_was_short_to_begin_with_is_left_alone():
    days = _used_days(("07:30", "08:00"), ("18:00", "22:00"))
    assert suggest_from_days([days], _week(("07:30", "08:00"), ("18:00", "22:00"))) == []


def test_block_nobody_uses_is_removed():
    (s,) = _suggest(_history(("18:00", "22:00")), _week(("06:00", "08:00"), ("18:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_REMOVE_BLOCK, "06:00:00", "08:00:00")


def test_room_used_far_from_any_block_gets_a_new_one():
    (s,) = _suggest(_history(("06:00", "08:00"), ("18:00", "22:00")), _week(("18:00", "22:00")))
    assert (s["kind"], s["from"], s["to"]) == (KIND_ADD_BLOCK, "06:00:00", "08:00:00")


def test_change_under_half_an_hour_is_ignored():
    assert _suggest(_history(("09:00", "21:45")), _week(("09:00", "22:00"))) == []


def test_weekdays_with_the_same_blocks_are_pooled_and_others_kept_apart():
    """Weekend blocks differ: the weekday habit must not leak into them."""
    workdays = WEEKDAYS[:5]
    blocks = {**_week(("09:00", "22:00"), days=workdays), **{d: _week(("10:00", "23:00"))[d] for d in WEEKDAYS[5:]}}
    rows: list[dict] = []
    for i in range(21):
        day = FIRST + timedelta(days=i)
        rows += _day_rows(day, ("09:00", "21:00") if day.weekday() < 5 else ("10:00", "23:00"))
    (s,) = _suggest(rows, blocks)
    assert s["weekdays"] == list(workdays)
    assert (s["kind"], s["from"]) == (KIND_SHORTEN_END, "21:00:00")
    assert s["days"] == 15


def test_too_few_days_give_no_suggestion():
    assert _suggest(_history(("09:00", "21:00"), days=MIN_DAYS - 1), _week(("09:00", "22:00"))) == []
    assert len(_suggest(_history(("09:00", "21:00"), days=MIN_DAYS), _week(("09:00", "22:00")))) == 1


def test_today_and_days_older_than_the_lookback_are_left_out():
    rows = _history(("09:00", "21:00")) + _day_rows(TODAY, ("09:00", "22:00"))
    assert len(suggest_schedule_changes(rows, _week(("09:00", "22:00")), _local, TODAY)) == 1
    assert suggest_schedule_changes(rows, _week(("09:00", "22:00")), _local, TODAY + timedelta(days=80)) == []


def test_short_pulses_do_not_count_as_presence():
    """A pet crossing the room every few minutes at night: on for one sample in five."""
    rows = _history(("09:00", "22:00"))
    for row in rows:
        minute = int(row["timestamp"] % 86400 // 60)
        if minute < 6 * 60 and minute % 15 == 0:
            row["occupied"] = 1.0
    assert _suggest(rows, _week(("09:00", "22:00"))) == []


def test_single_occupied_quarter_does_not_count():
    """Somebody in the room for a quarter of an hour at 03:00, every night."""
    assert _suggest(_history(("03:00", "03:15"), ("09:00", "22:00")), _week(("09:00", "22:00"))) == []


def test_days_away_or_on_vacation_are_not_days_the_room_was_empty():
    """Two weeks at home using the room, then a week away: the block stays."""
    rows = _history(("09:00", "22:00"), days=14)
    for i in range(14, 21):
        rows += _day_rows(FIRST + timedelta(days=i), reason="vacation" if i % 2 else "away")
    assert _suggest(rows, _week(("09:00", "22:00"))) == []


def test_rows_of_another_schedule_are_ignored():
    """Early-shift weeks leave at 20:00, normal weeks at 22:00: each schedule sees its own days."""
    rows: list[dict] = []
    for i in range(42):
        early = (i // 7) % 2 == 0
        rows += _day_rows(
            FIRST - timedelta(days=21) + timedelta(days=i),
            ("09:00", "20:00" if early else "22:00"),
            schedule="schedule.early" if early else "schedule.normal",
        )
    blocks = _week(("09:00", "22:00"))
    assert _suggest(rows, blocks, schedule_entity_id="schedule.normal", only_tagged=True) == []
    (s,) = _suggest(rows, blocks, schedule_entity_id="schedule.early", only_tagged=True)
    assert (s["kind"], s["from"]) == (KIND_SHORTEN_END, "20:00:00")


def test_rows_without_schedule_count_only_for_a_single_schedule_room():
    rows = _history(("09:00", "21:00"))
    blocks = _week(("09:00", "22:00"))
    assert len(_suggest(rows, blocks, schedule_entity_id="schedule.only")) == 1
    assert _suggest(rows, blocks, schedule_entity_id="schedule.one_of_two", only_tagged=True) == []


def test_corrupt_rows_are_skipped():
    rows = _history(("09:00", "21:00")) + [{"timestamp": "x"}, {"occupied": 1.0}, {"timestamp": _ts(FIRST, 5)}]
    assert len(_suggest(rows, _week(("09:00", "22:00")))) == 1


def test_heated_slots_reads_times_and_strings():
    from datetime import time

    slots = heated_slots(
        {"monday": [{"from": time(7, 0), "to": "08:00:00"}, {"from": "23:00:00", "to": "24:00:00"}]}, "monday"
    )
    assert [i for i, on in enumerate(slots) if on] == [28, 29, 30, 31, 92, 93, 94, 95]
    assert not any(heated_slots({}, "tuesday"))


def test_presence_continues_across_midnight():
    """A run and a short pause are the same thing on both sides of midnight."""
    rows = _day_rows(FIRST, ("23:45", "24:00")) + _day_rows(
        FIRST + timedelta(days=1), ("00:00", "00:15"), ("00:45", "01:15")
    )
    used = used_slots(occupancy_slots(rows, _local))
    assert used[FIRST][-1] is True
    assert used[FIRST + timedelta(days=1)][:5] == [True] * 5
    assert used[FIRST + timedelta(days=1)][5] is False


def test_pause_with_missing_data_is_not_filled():
    rows = [
        r
        for r in _day_rows(FIRST, ("08:00", "09:00"), ("09:30", "10:30"))
        if not 9 * 60 <= r["timestamp"] % 86400 // 60 < 9 * 60 + 30
    ]
    used = used_slots(occupancy_slots(rows, _local))[FIRST]
    assert used[36:38] == [None, None]
    assert used_slots({}) == {}


def test_time_without_an_answer_from_the_sensors_is_not_an_empty_room():
    """Before the room had a sensor the history says nothing: no suggestion from those days."""
    rows = _history(("09:00", "22:00"))
    for row in rows:
        row["occupied"] = ""
        row["model_occupancy"] = 0.0
    assert _suggest(rows, _week(("09:00", "22:00"))) == []


def _coast(minutes: int):
    return lambda _weekday, _minute: minutes


def test_inertia_shortens_an_extension_and_says_until_when_the_room_stays_warm():
    """Used until 23:30, warm for an hour without heating: heat until 22:30."""
    days = _used_days(("09:00", "23:30"))
    (s,) = suggest_from_days([days], _week(("09:00", "22:00")), _coast(60))
    assert (s.kind, s.start_min, s.end_min, s.warm_until_min) == (
        KIND_EXTEND_END,
        _clock("22:00"),
        _clock("22:30"),
        _clock("23:30"),
    )
    assert s.as_dict()["warm_until"] == "23:30:00"


def test_inertia_ends_a_block_the_room_uses_to_its_end_earlier():
    days = _used_days(("09:00", "22:00"))
    (s,) = suggest_from_days([days], _week(("09:00", "22:00")), _coast(50))
    assert (s.kind, s.start_min, s.end_min, s.warm_until_min) == (
        KIND_SHORTEN_END,
        _clock("21:15"),
        _clock("22:00"),
        _clock("22:00"),
    )


def test_inertia_moves_a_shortened_end_further():
    days = _used_days(("09:00", "21:00"))
    (s,) = suggest_from_days([days], _week(("09:00", "22:00")), _coast(30))
    assert (s.kind, s.start_min, s.end_min, s.warm_until_min) == (
        KIND_SHORTEN_END,
        _clock("20:30"),
        _clock("22:00"),
        _clock("21:00"),
    )


def test_inertia_does_not_move_an_applied_end_again():
    """Used until 22:00 one day in two: once the end moves to 21:30, the half-used time after it
    is still the room's use, and the next analysis leaves the block as it is."""
    late = _used_days(("09:00", "22:00"))
    early = _used_days(("09:00", "21:00"))
    days = {d: (late if i % 2 else early)[d] for i, d in enumerate(late)}
    (s,) = suggest_from_days([days], _week(("09:00", "22:00")), _coast(30))
    assert (s.kind, s.start_min, s.end_min, s.warm_until_min) == (
        KIND_SHORTEN_END,
        _clock("21:30"),
        _clock("22:00"),
        _clock("22:00"),
    )
    assert suggest_from_days([days], _week(("09:00", "21:30")), _coast(30)) == []


def test_inertia_counts_half_used_time_after_an_extension():
    """Used until 22:00 always and until 23:00 one day in two: heat until 22:30 at most."""
    late = _used_days(("09:00", "23:00"))
    early = _used_days(("09:00", "22:00"))
    days = {d: (late if i % 2 else early)[d] for i, d in enumerate(late)}
    (s,) = suggest_from_days([days], _week(("09:00", "21:00")), _coast(30))
    assert (s.kind, s.start_min, s.end_min, s.warm_until_min) == (
        KIND_EXTEND_END,
        _clock("21:00"),
        _clock("22:30"),
        _clock("23:00"),
    )
    assert suggest_from_days([days], _week(("09:00", "22:30")), _coast(30)) == []


def test_inertia_leaves_an_end_without_enough_days_where_it_is():
    """Too few days around 22:00 to tell whether the room is used: the end does not move."""
    days = _used_days(("09:00", "22:00"))
    for day in list(days)[: len(days) - MIN_DAYS + 1]:
        days[day][_clock("21:45") // SLOT_MINUTES] = None
    assert suggest_from_days([days], _week(("09:00", "22:00")), _coast(30)) == []


def test_inertia_leaves_at_least_an_hour_of_the_block():
    days = _used_days(("20:00", "21:00"))
    assert suggest_from_days([days], _week(("20:00", "21:00")), _coast(120)) == []


def test_inertia_is_capped():
    days = _used_days(("06:00", "22:00"))
    (s,) = suggest_from_days([days], _week(("06:00", "22:00")), _coast(600))
    assert (s.start_min, s.end_min) == (_clock("21:00"), _clock("22:00"))


def test_inertia_does_not_end_a_block_that_goes_on_past_midnight():
    days = _used_days(("00:00", "24:00"))
    assert suggest_from_days([days], _week(("00:00", "24:00")), _coast(60)) == []


def test_without_inertia_the_end_is_where_the_room_is_used():
    days = _used_days(("09:00", "22:00"))
    assert suggest_from_days([days], _week(("09:00", "22:00")), _coast(0)) == []
    assert suggest_from_days([days], _week(("09:00", "22:00"))) == []


def test_inertia_ends_a_whole_day_block_whose_start_moves():
    days = _used_days(("06:30", "23:00"))
    first, second = suggest_from_days([days], _week(("00:00", "24:00")), _coast(60))
    assert (first.kind, first.end_min) == (KIND_SHORTEN_START, _clock("06:30"))
    assert (second.kind, second.start_min, second.warm_until_min) == (
        KIND_SHORTEN_END,
        _clock("22:00"),
        _clock("23:00"),
    )


def test_weekdays_with_enough_days_are_judged_one_by_one_and_merged_again():
    """Five weeks: weekdays leave at 21:00, the weekend stays until 23:30."""
    work = _used_days(("09:00", "21:00"), days=35)
    weekend = _used_days(("09:00", "23:30"), days=35)
    days = {d: (weekend if d.weekday() >= 5 else work)[d] for d in work}
    first, second = suggest_from_days([days], _week(("09:00", "22:00")))
    assert (first.kind, first.weekdays, first.start_min, first.days) == (
        KIND_SHORTEN_END,
        WEEKDAYS[:5],
        _clock("21:00"),
        25,
    )
    assert (second.kind, second.weekdays, second.end_min, second.days) == (
        KIND_EXTEND_END,
        WEEKDAYS[5:],
        _clock("23:30"),
        10,
    )


def test_too_few_days_of_each_weekday_pool_them_as_before():
    """Two weeks: the weekend habit is outvoted, nothing is suggested for it on its own."""
    work = _used_days(("09:00", "21:00"))
    weekend = _used_days(("09:00", "23:30"))
    days = {d: (weekend if d.weekday() >= 5 else work)[d] for d in work}
    suggestions = suggest_from_days([days], _week(("09:00", "22:00")))
    assert all(s.weekdays == WEEKDAYS for s in suggestions)
