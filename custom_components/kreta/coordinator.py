"""Data coordinator for Kreta."""

from __future__ import annotations

import html
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api.client import KretaApiClient
from .api.exceptions import CannotConnectError, InvalidAuthError, KretaApiError
from .api.models import (
    AnnouncedTest,
    Grade,
    HomeworkItem,
    MergedCalendarEvent,
    SchoolYearMilestone,
    StudentProfile,
)
from .const import (
    CONF_LOOKAHEAD_WEEKS,
    CONF_REFRESH_HOURS,
    CONF_USER_ID,
    DEFAULT_LOOKAHEAD_WEEKS,
    DEFAULT_REFRESH_HOURS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class KretaCoordinatorData:
    """Normalized coordinator payload."""

    profile: StudentProfile
    events: list[MergedCalendarEvent]
    lessons_count: int
    tests_count: int
    range_start: datetime
    range_end: datetime
    payload_json: str
    compact_payload_json: str
    grades: list[Grade]
    grades_json: str
    homework: list[HomeworkItem]
    homework_json: str
    school_year_calendar: list[SchoolYearMilestone]
    school_year_json: str
    last_success: datetime
    subject_averages: list[dict] = field(default_factory=list)
    # Homework fetched with a longer due-date horizon, so items assigned
    # today with a far-off deadline still show up in the daily summary.
    all_homework: list[HomeworkItem] = field(default_factory=list)


# Extra days past the timetable window to look for homework deadlines.
HOMEWORK_EXTRA_DAYS = 28
HOMEWORK_CHUNK_DAYS = 7
# Days before the current week whose lessons, tests and homework are kept, so
# the dashboard can page back and show what happened in earlier lessons.
HISTORY_DAYS = 14
HISTORY_CHUNK_DAYS = 7

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def homework_plain_text(description: str | None) -> str:
    """Return a homework description with HTML tags removed."""
    if not description:
        return ""
    text = re.sub(r"<br\s*/?>|</p>", "\n", description, flags=re.IGNORECASE)
    text = html.unescape(_HTML_TAG_RE.sub("", text)).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def homework_assigned_on(item: HomeworkItem) -> date | None:
    """Return the school day a homework item was given on."""
    return item.lesson_date or item.assigned_date


def _daily_homework_dict(item: HomeworkItem) -> dict:
    data = item.as_dict()
    data["text"] = homework_plain_text(item.description)
    return data


def homework_for_day(homework: list[HomeworkItem], day: date) -> dict:
    """Split homework into what was given on ``day`` and what is due on it."""
    given = [item for item in homework if homework_assigned_on(item) == day]
    due = [item for item in homework if item.due_date == day]
    given.sort(key=lambda item: (item.lesson_index or 99, item.subject_name))
    due.sort(key=lambda item: item.subject_name)
    return {
        "date": day.isoformat(),
        "given_count": len(given),
        "due_count": len(due),
        "given": [_daily_homework_dict(item) for item in given],
        "due": [_daily_homework_dict(item) for item in due],
    }


def next_school_day(events: list[MergedCalendarEvent], after: date) -> date:
    """Return the first day after ``after`` that has a lesson.

    Falls back to the next weekday when the timetable has no later lesson.
    """
    lesson_days = sorted(
        {
            event.start.date()
            for event in events
            if event.source != "exam_only" and event.start.date() > after
        }
    )
    if lesson_days:
        return lesson_days[0]
    day = after + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


# Grade types that are final marks, not part of the running subject average.
_NON_AVERAGED_GRADE_TYPES = frozenset({"felevi_jegy_ertekeles", "evvegi_jegy_ertekeles"})


def school_year_start(today: date) -> date:
    """Return September 1st of the school year that contains ``today``."""
    year = today.year if today.month >= 9 else today.year - 1
    return date(year, 9, 1)


def compute_subject_averages(grades: list[Grade]) -> list[dict]:
    """Compute weighted per-subject averages the way the Kreta app shows them.

    Only numeric marks (1-5) count; half-year and end-of-year marks are
    excluded, as are non-mark value types (e.g. percentages or text). Each
    mark is weighted by ``weight_percent`` (100 when absent), so a 200 %
    mark counts twice.
    """
    totals: dict[str, list[float]] = {}
    for grade in grades:
        if grade.numeric_value is None or not 1 <= grade.numeric_value <= 5:
            continue
        if grade.type_code in _NON_AVERAGED_GRADE_TYPES:
            continue
        if grade.value_type not in (None, "Osztalyzat"):
            continue
        weight = (grade.weight_percent if grade.weight_percent is not None else 100) / 100
        if weight <= 0:
            continue
        entry = totals.setdefault(grade.subject_name, [0.0, 0.0, 0])
        entry[0] += grade.numeric_value * weight
        entry[1] += weight
        entry[2] += 1
    return [
        {
            "subject_name": subject,
            "average": round(weighted_sum / weight_sum, 2),
            "grade_count": count,
        }
        for subject, (weighted_sum, weight_sum, count) in sorted(totals.items())
    ]


def _start_of_current_week() -> date:
    """Return the Monday of the current week."""
    today = dt_util.now().date()
    return today - timedelta(days=today.weekday())


def _event_sort_key(event: MergedCalendarEvent) -> tuple[datetime, datetime, str]:
    """Sort merged events deterministically."""
    return (event.start, event.end, event.uid)


def merge_lessons_and_tests(
    lessons: list[MergedCalendarEvent],
    tests: list[AnnouncedTest],
) -> list[MergedCalendarEvent]:
    """Merge tests into lessons when a stable correlation exists."""
    merged: list[MergedCalendarEvent] = []
    used_test_indexes: set[int] = set()

    for lesson in lessons:
        matching_test: AnnouncedTest | None = None
        for index, announced_test in enumerate(tests):
            if index in used_test_indexes:
                continue
            if announced_test.test_date != lesson.start.date():
                continue
            if (
                announced_test.lesson_index is not None
                and lesson.lesson_index is not None
                and announced_test.lesson_index != lesson.lesson_index
            ):
                continue
            if (
                announced_test.subject_name
                and lesson.subject_name
                and announced_test.subject_name.casefold() != lesson.subject_name.casefold()
            ):
                continue
            matching_test = announced_test
            used_test_indexes.add(index)
            break

        if matching_test is None:
            merged.append(lesson)
            continue

        description_parts = [lesson.description]
        description_parts.append(
            "\n".join(
                part
                for part in (
                    "Bejelentett szamonkeres",
                    f"Tema: {matching_test.theme}" if matching_test.theme else None,
                    f"Mod: {matching_test.mode}" if matching_test.mode else None,
                    (
                        f"Rogzito tanar: {matching_test.teacher_name}"
                        if matching_test.teacher_name
                        else None
                    ),
                )
                if part
            )
        )
        merged.append(
            MergedCalendarEvent(
                uid=lesson.uid,
                start=lesson.start,
                end=lesson.end,
                summary=lesson.summary,
                description="\n\n".join(part for part in description_parts if part),
                location=lesson.location,
                lesson_index=lesson.lesson_index,
                subject_name=lesson.subject_name,
                exam=matching_test,
                source="lesson_with_exam",
                topic=lesson.topic,
                teacher_name=lesson.teacher_name,
                homework_uid=lesson.homework_uid,
            )
        )

    for index, announced_test in enumerate(tests):
        if index in used_test_indexes:
            continue
        start = dt_util.as_local(
            datetime.combine(
                announced_test.test_date,
                time(hour=0, minute=0, tzinfo=dt_util.DEFAULT_TIME_ZONE),
            )
        )
        end = start + timedelta(days=1)
        description = "\n".join(
            part
            for part in (
                "Onallo szamonkeres esemeny",
                f"Tema: {announced_test.theme}" if announced_test.theme else None,
                f"Mod: {announced_test.mode}" if announced_test.mode else None,
                (
                    f"Rogzito tanar: {announced_test.teacher_name}"
                    if announced_test.teacher_name
                    else None
                ),
            )
            if part
        )
        merged.append(
            MergedCalendarEvent(
                uid=f"exam-{announced_test.test_date.isoformat()}-{index}",
                start=start,
                end=end,
                summary=f"Szamonkeres - {announced_test.subject_name}",
                description=description,
                location=None,
                lesson_index=announced_test.lesson_index,
                subject_name=announced_test.subject_name,
                exam=announced_test,
                source="exam_only",
            )
        )

    merged.sort(key=_event_sort_key)
    return merged


def link_homework_to_lessons(
    homework: list[HomeworkItem],
    lessons: list[MergedCalendarEvent],
) -> list[HomeworkItem]:
    """Attach the lesson a homework item was assigned in.

    Kreta records the link on the lesson side (``HaziFeladatUid``), so a
    homework item is matched to the lesson whose ``homework_uid`` equals the
    homework's ``uid``. Only lessons inside the fetched window can match;
    homework assigned earlier keeps whatever ``lesson_date`` the API gave.
    """
    by_uid = {lesson.homework_uid: lesson for lesson in lessons if lesson.homework_uid}
    for item in homework:
        lesson = by_uid.get(item.uid) if item.uid else None
        if lesson is None:
            continue
        item.lesson_index = lesson.lesson_index
        if item.lesson_date is None:
            item.lesson_date = lesson.start.date()
    return homework


class KretaDataUpdateCoordinator(DataUpdateCoordinator[KretaCoordinatorData]):
    """Coordinator for Kreta data."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: KretaApiClient,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.config_entry = config_entry
        self.last_error_message: str | None = None
        self.last_error_time: datetime | None = None
        refresh_hours = config_entry.options.get(
            CONF_REFRESH_HOURS,
            config_entry.data.get(CONF_REFRESH_HOURS, DEFAULT_REFRESH_HOURS),
        )
        super().__init__(
            hass,
            logger=_LOGGER,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=timedelta(hours=refresh_hours),
            config_entry=config_entry,
        )

    async def _async_get_later_homework(
        self, week_end: date, known: list[HomeworkItem]
    ) -> list[HomeworkItem]:
        """Fetch homework due after the timetable window, best effort.

        Kreta rejects long date ranges on HaziFeladatok, so the extra
        horizon is fetched in short chunks, and a failing chunk is skipped
        rather than failing the whole refresh.
        """
        seen = {item.uid for item in known if item.uid}
        later: list[HomeworkItem] = []
        chunk_start = week_end + timedelta(days=1)
        horizon = week_end + timedelta(days=HOMEWORK_EXTRA_DAYS)
        while chunk_start <= horizon:
            chunk_end = min(chunk_start + timedelta(days=HOMEWORK_CHUNK_DAYS - 1), horizon)
            try:
                items = await self.client.async_get_homework(chunk_start, chunk_end)
            except KretaApiError as err:
                _LOGGER.debug("Skipping later homework %s → %s: %s", chunk_start, chunk_end, err)
                items = []
            for item in items:
                if item.uid and item.uid in seen:
                    continue
                if item.uid:
                    seen.add(item.uid)
                later.append(item)
            chunk_start = chunk_end + timedelta(days=1)
        return later

    async def _async_get_history(
        self, history_start: date, week_start: date
    ) -> tuple[list[MergedCalendarEvent], list[AnnouncedTest], list[HomeworkItem]]:
        """Fetch lessons, tests and homework before the current week, best effort.

        The range is fetched in short chunks and a failing request is skipped,
        so the past days never break the refresh of the current window.
        """
        lessons: list[MergedCalendarEvent] = []
        tests: list[AnnouncedTest] = []
        homework: list[HomeworkItem] = []
        chunk_start = history_start
        while chunk_start < week_start:
            chunk_end = min(
                chunk_start + timedelta(days=HISTORY_CHUNK_DAYS - 1),
                week_start - timedelta(days=1),
            )
            for target, fetch in (
                (lessons, self.client.async_get_lessons),
                (tests, self.client.async_get_announced_tests),
                (homework, self.client.async_get_homework),
            ):
                try:
                    target.extend(await fetch(chunk_start, chunk_end))
                except KretaApiError as err:
                    _LOGGER.debug(
                        "Skipping history %s %s → %s: %s",
                        getattr(fetch, "__name__", "request"),
                        chunk_start,
                        chunk_end,
                        err,
                    )
            chunk_start = chunk_end + timedelta(days=1)
        return lessons, tests, homework

    async def _async_update_data(self) -> KretaCoordinatorData:
        """Fetch and normalize Kreta data."""
        lookahead_weeks = self.config_entry.options.get(
            CONF_LOOKAHEAD_WEEKS,
            self.config_entry.data.get(CONF_LOOKAHEAD_WEEKS, DEFAULT_LOOKAHEAD_WEEKS),
        )

        week_start = _start_of_current_week()
        week_end = week_start + timedelta(weeks=lookahead_weeks) - timedelta(days=1)
        history_start = week_start - timedelta(days=HISTORY_DAYS)
        range_start = dt_util.as_local(
            datetime.combine(history_start, time.min, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        )
        range_end = dt_util.as_local(
            datetime.combine(week_end, time.max, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        )

        _LOGGER.info(
            "Fetching Kreta data for %s (%s → %s, %d-week lookahead)",
            self.config_entry.data[CONF_USER_ID],
            week_start,
            week_end,
            lookahead_weeks,
        )

        grades_start = week_start - timedelta(weeks=lookahead_weeks)
        year_start = school_year_start(dt_util.now().date())

        try:
            profile = await self.client.async_get_student_profile()
            lessons = await self.client.async_get_lessons(week_start, week_end)
            tests = await self.client.async_get_announced_tests(week_start, week_end)
            homework = await self.client.async_get_homework(week_start, week_end)
            # Fetch the whole school year once: the full set feeds the subject
            # averages, while the exposed grade list keeps its existing window.
            year_grades = await self.client.async_get_grades(
                min(year_start, grades_start), week_end
            )
            school_year_calendar = await self.client.async_get_school_year_calendar()
        except InvalidAuthError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise ConfigEntryAuthFailed("Kreta authentication failed") from err
        except CannotConnectError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise UpdateFailed(str(err)) from err
        except KretaApiError as err:
            self.last_error_message = str(err)
            self.last_error_time = dt_util.utcnow()
            raise UpdateFailed(str(err)) from err

        past_lessons, past_tests, past_homework = await self._async_get_history(
            history_start, week_start
        )
        known_uids = {item.uid for item in homework if item.uid}
        past_homework = [
            item
            for item in past_homework
            if not (item.uid and item.uid in known_uids) and item.due_date < week_start
        ]
        lessons = past_lessons + lessons
        tests = past_tests + tests
        all_homework = (
            past_homework
            + homework
            + await self._async_get_later_homework(week_end, homework)
        )
        merged_events = merge_lessons_and_tests(lessons, tests)
        link_homework_to_lessons(all_homework, lessons)

        _LOGGER.info(
            "Kreta data refreshed: %d lessons, %d announced tests → %d calendar events",
            len(lessons),
            len(tests),
            len(merged_events),
        )
        payload = {
            "student": profile.as_dict(),
            "events": [event.as_dict() for event in merged_events],
            "generated_at": dt_util.utcnow().isoformat(),
            "range_start": range_start.isoformat(),
            "range_end": range_end.isoformat(),
            "counts": {"lessons": len(lessons), "tests": len(tests), "events": len(merged_events)},
            "source": {
                "entry_id": self.config_entry.entry_id,
                "klik_id": self.config_entry.data["klik_id"],
                "user_id": self.config_entry.data[CONF_USER_ID],
            },
        }

        days: dict[str, list] = defaultdict(list)
        for event in merged_events:
            days[event.start.date().isoformat()].append(event.as_compact_dict())
        compact_payload = {
            "student": profile.as_dict(),
            "days": dict(days),
            "generated_at": dt_util.utcnow().isoformat(),
            "range_start": range_start.date().isoformat(),
            "range_end": range_end.date().isoformat(),
            "counts": {"lessons": len(lessons), "tests": len(tests), "events": len(merged_events)},
        }

        grades = [grade for grade in year_grades if grade.grade_date >= grades_start]
        subject_averages = compute_subject_averages(
            [grade for grade in year_grades if grade.grade_date >= year_start]
        )
        # The JSON list holds the whole school year (like the Kreta app); the
        # grade count sensors keep the shorter recent window.
        json_grades_start = min(year_start, grades_start)
        grades_payload = {
            "range_start": json_grades_start.isoformat(),
            "range_end": week_end.isoformat(),
            "grades": [
                grade.as_dict() for grade in year_grades if grade.grade_date >= json_grades_start
            ],
            "averages_since": year_start.isoformat(),
            "subject_averages": subject_averages,
        }
        homework_payload = {
            "range_start": history_start.isoformat(),
            "range_end": week_end.isoformat(),
            "homework": [item.as_dict() for item in past_homework + homework],
        }
        school_year_payload = {
            "milestones": [milestone.as_dict() for milestone in school_year_calendar],
        }

        self.last_error_message = None
        self.last_error_time = None
        return KretaCoordinatorData(
            profile=profile,
            events=merged_events,
            lessons_count=len(lessons),
            tests_count=len(tests),
            range_start=range_start,
            range_end=range_end,
            payload_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            compact_payload_json=json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":")),
            grades=grades,
            grades_json=json.dumps(grades_payload, ensure_ascii=False, separators=(",", ":")),
            homework=homework,
            homework_json=json.dumps(homework_payload, ensure_ascii=False, separators=(",", ":")),
            school_year_calendar=school_year_calendar,
            school_year_json=json.dumps(school_year_payload, ensure_ascii=False, separators=(",", ":")),
            last_success=dt_util.utcnow(),
            subject_averages=subject_averages,
            all_homework=all_homework,
        )
