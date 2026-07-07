from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, asdict
from zoneinfo import ZoneInfo

from loguru import logger

from .amocrm import AmoCRMError, AmoUser, ReadOnlyAmoCRMClient
from .config import Config
from .storage import Store

ACTIVITY_EVENT_TYPES = ("task_completed", "common_note_added", "incoming_call", "outgoing_call")
COUNT_EVENT_TYPES = ("task_completed", "task_deadline_changed")
FETCH_EVENT_TYPES = tuple(sorted(set(ACTIVITY_EVENT_TYPES + COUNT_EVENT_TYPES)))
REPORT_SNAPSHOT_VERSION = 3
ASSISTANT_USER_ID = 13798518
EVENT_USER_ALIASES = {0: ASSISTANT_USER_ID}


@dataclass
class EmployeeStats:
    amo_user_id: int
    name: str
    continuous_work_seconds: int = 0
    activity_events: int = 0
    task_completed_count: int = 0
    task_deadline_changed_count: int = 0
    bonus_program_notified_changes_count: int = 0
    overdue_tasks_count: int = 0
    first_event_at: str | None = None
    last_event_at: str | None = None
    incoming_calls_counted: int = 0
    outgoing_calls_counted: int = 0
    notes_counted: int = 0


def account_timezone(client: ReadOnlyAmoCRMClient) -> str:
    settings = client.account_datetime_settings()
    return settings.get("timezone") or "UTC"


def effective_timezone(client: ReadOnlyAmoCRMClient, store: Store) -> str:
    override = store.get_setting("timezone")
    if override:
        return override
    cached = store.get_setting("account_timezone_cache")
    if cached:
        return cached
    timezone_name = account_timezone(client)
    store.set_setting("account_timezone_cache", timezone_name)
    return timezone_name


def effective_int(store: Store, key: str, default: int) -> int:
    value = store.get_setting(key)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def employee_name_map(client: ReadOnlyAmoCRMClient) -> dict[int, AmoUser]:
    return {user.id: user for user in (AmoUser.from_payload(item) for item in client.users())}


def bonus_program_field_event_type(field_id: int) -> str | None:
    if field_id <= 0:
        return None
    return f"custom_field_{field_id}_value_changed"


def report_event_types(config: Config) -> tuple[str, ...]:
    event_types = set(FETCH_EVENT_TYPES)
    bonus_event_type = bonus_program_field_event_type(config.bonus_program_field_id)
    if bonus_event_type:
        event_types.add(bonus_event_type)
    return tuple(sorted(event_types))


def _dedupe_events(events: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {}
    for event in events:
        event_id = event.get("id")
        key = str(event_id) if event_id is not None else f"{event.get('type')}:{event.get('created_at')}:{event.get('created_by')}:{event.get('entity_id')}"
        by_id[key] = event
    return sorted(by_id.values(), key=lambda item: (item.get("created_at", 0), str(item.get("id"))))


def build_daily_report(
    client: ReadOnlyAmoCRMClient,
    store: Store,
    config: Config,
    report_date: dt.date,
) -> tuple[str, dict]:
    started = time.monotonic()
    logger.info("report {}: build started", report_date)
    tz_name = effective_timezone(client, store)
    tz = ZoneInfo(tz_name)
    employees = store.employees(active_only=True)
    logger.info("report {}: timezone={} employees={}", report_date, tz_name, len(employees))
    if not employees:
        text = f"Отчет за {report_date.isoformat()}\n\nСотрудники для отслеживания не выбраны."
        return text, {"date": report_date.isoformat(), "timezone": tz_name, "employees": []}

    logger.info("report {}: loading amoCRM users", report_date)
    try:
        users_by_id = employee_name_map(client)
    except AmoCRMError as exc:
        logger.warning("report {}: amoCRM users unavailable, using local employee names: {}", report_date, exc)
        users_by_id = {}
    employee_ids = [int(row["amo_user_id"]) for row in employees]
    event_user_ids = sorted(set(employee_ids) | set(EVENT_USER_ALIASES))
    start = dt.datetime.combine(report_date, dt.time.min, tz)
    end = dt.datetime.combine(report_date, dt.time.max.replace(microsecond=0), tz)
    bonus_event_type = bonus_program_field_event_type(config.bonus_program_field_id)
    logger.info("report {}: loading events window={}..{} users={} types={}", report_date, int(start.timestamp()), int(end.timestamp()), len(event_user_ids), FETCH_EVENT_TYPES)
    events = client.events(int(start.timestamp()), int(end.timestamp()), FETCH_EVENT_TYPES, event_user_ids)
    if bonus_event_type:
        logger.info("report {}: loading bonus program field events type={}", report_date, bonus_event_type)
        bonus_events = client.events(int(start.timestamp()), int(end.timestamp()), (bonus_event_type,), event_user_ids)
        events = _dedupe_events([*events, *bonus_events])
    logger.info("report {}: loaded events={}", report_date, len(events))
    events_by_user: dict[int, list[dict]] = {user_id: [] for user_id in employee_ids}
    for event in events:
        created_by = int(event.get("created_by") or 0)
        target_user_id = EVENT_USER_ALIASES.get(created_by, created_by)
        if target_user_id in events_by_user:
            events_by_user[target_user_id].append(event)

    stats: list[EmployeeStats] = []
    for index, row in enumerate(employees, start=1):
        user_id = int(row["amo_user_id"])
        user = users_by_id.get(user_id)
        name = row.get("display_name") or (user.name if user else str(user_id))
        logger.info(
            "report {}: employee {}/{} {} ({}) events={}",
            report_date,
            index,
            len(employees),
            name,
            user_id,
            len(events_by_user.get(user_id, [])),
        )
        user_stats = _stats_for_user(
            client=client,
            store=store,
            config=config,
            user_id=user_id,
            name=name,
            events=events_by_user.get(user_id, []),
            day_end_ts=int(end.timestamp()),
            tz=tz,
            bonus_program_event_type=bonus_event_type,
        )
        logger.info(
            "report {}: employee {} done work={}s completed={} deadline_changes={} bonus_changes={} overdue={} activity={}",
            report_date,
            user_id,
            user_stats.continuous_work_seconds,
            user_stats.task_completed_count,
            user_stats.task_deadline_changed_count,
            user_stats.bonus_program_notified_changes_count,
            user_stats.overdue_tasks_count,
            user_stats.activity_events,
        )
        stats.append(user_stats)

    text = render_report(report_date, tz_name, stats)
    raw = {
        "date": report_date.isoformat(),
        "timezone": tz_name,
        "snapshot_version": REPORT_SNAPSHOT_VERSION,
        "employees": [asdict(item) for item in stats],
    }
    logger.info("report {}: build finished in {:.1f}s", report_date, time.monotonic() - started)
    return text, raw


def _stats_for_user(
    client: ReadOnlyAmoCRMClient,
    store: Store,
    config: Config,
    user_id: int,
    name: str,
    events: list[dict],
    day_end_ts: int,
    tz: ZoneInfo,
    bonus_program_event_type: str | None,
) -> EmployeeStats:
    activity_timestamps: list[int] = []
    stats = EmployeeStats(amo_user_id=user_id, name=name)

    for event in sorted(events, key=lambda item: (item.get("created_at", 0), str(item.get("id")))):
        event_type = event.get("type")
        if event_type == "task_completed":
            stats.task_completed_count += 1
        elif event_type == "task_deadline_changed":
            stats.task_deadline_changed_count += 1
        elif bonus_program_event_type and event_type == bonus_program_event_type:
            stats.bonus_program_notified_changes_count += 1

        if _is_activity_event(client, store, config, event):
            created_at = int(event.get("created_at") or 0)
            activity_timestamps.append(created_at)
            if event_type == "common_note_added":
                stats.notes_counted += 1
            elif event_type == "incoming_call":
                stats.incoming_calls_counted += 1
            elif event_type == "outgoing_call":
                stats.outgoing_calls_counted += 1

    deduped = sorted(set(activity_timestamps))
    stats.activity_events = len(deduped)
    gap_seconds = effective_int(store, "work_session_gap_minutes", config.work_session_gap_minutes) * 60
    stats.continuous_work_seconds = continuous_work_seconds(deduped, gap_seconds)
    if deduped:
        stats.first_event_at = dt.datetime.fromtimestamp(deduped[0], tz).strftime("%H:%M:%S")
        stats.last_event_at = dt.datetime.fromtimestamp(deduped[-1], tz).strftime("%H:%M:%S")
    logger.info("employee {}: loading overdue tasks up to {}", user_id, day_end_ts)
    stats.overdue_tasks_count = len(client.incomplete_tasks_due_to(user_id, day_end_ts))
    return stats


def _is_activity_event(
    client: ReadOnlyAmoCRMClient,
    store: Store,
    config: Config,
    event: dict,
) -> bool:
    event_type = event.get("type")
    if event_type in ("task_completed", "common_note_added"):
        return True
    if event_type not in ("incoming_call", "outgoing_call"):
        return False

    duration = call_duration(client, store, event)
    threshold = (
        effective_int(store, "incoming_call_min_duration_seconds", config.incoming_call_min_duration_seconds)
        if event_type == "incoming_call"
        else effective_int(store, "outgoing_call_min_duration_seconds", config.outgoing_call_min_duration_seconds)
    )
    return duration > threshold


def call_duration(client: ReadOnlyAmoCRMClient, store: Store, event: dict) -> int:
    note_id = _event_note_id(event)
    if not note_id:
        return 0
    entity_type = str(event.get("entity_type") or "")
    entity_id = int(event.get("entity_id") or 0)
    note_key = f"{entity_type}:{entity_id}:{note_id}"
    note = store.cached_call_note(note_key)
    if note is None:
        logger.debug("call note cache miss: {} event={} entity={} {}", note_id, event.get("id"), entity_type, entity_id)
        note = client.note(entity_type, entity_id, note_id)
        store.put_call_note(note_key, note)
    else:
        logger.debug("call note cache hit: {}", note_key)
    duration = int((note.get("params") or {}).get("duration") or 0)
    logger.debug("call note duration: note={} duration={}s type={}", note_id, duration, event.get("type"))
    return duration


def _event_note_id(event: dict) -> int | None:
    for item in event.get("value_after") or []:
        note = item.get("note") or {}
        if note.get("id"):
            return int(note["id"])
    return None


def continuous_work_seconds(timestamps: list[int], max_gap_seconds: int) -> int:
    if len(timestamps) < 2:
        return 0
    total = 0
    previous = timestamps[0]
    for current in timestamps[1:]:
        gap = current - previous
        if 0 < gap <= max_gap_seconds:
            total += gap
        previous = current
    return total


def render_report(report_date: dt.date, timezone_name: str, stats: list[EmployeeStats]) -> str:
    lines = [
        f"CRM-активность за {report_date.strftime('%d.%m.%Y')}",
        f"Часовой пояс аккаунта: {timezone_name}",
        "",
    ]
    if not stats:
        lines.append("Сотрудники для отслеживания не выбраны.")
        return "\n".join(lines)

    for index, item in enumerate(sorted(stats, key=lambda s: s.name.lower()), start=1):
        lines.extend(
            [
                f"{index}. {item.name} ({item.amo_user_id})",
                f"Работа непрерывными сессиями: {format_duration(item.continuous_work_seconds)}",
                f"Завершение задач: {item.task_completed_count}",
                f"Изменение даты исполнения задач: {item.task_deadline_changed_count}",
                f"Уведомлен о бонусной программе: {item.bonus_program_notified_changes_count}",
                f"Просроченные задачи: {item.overdue_tasks_count}",
                f"Рабочие события: {item.activity_events}"
                + (f" ({item.first_event_at}-{item.last_event_at})" if item.first_event_at and item.last_event_at else ""),
                f"Состав событий: заметки {item.notes_counted}, входящие звонки {item.incoming_calls_counted}, исходящие звонки {item.outgoing_calls_counted}",
                "",
            ]
        )
    return "\n".join(lines).strip()


def render_employee_report(report_date: dt.date, timezone_name: str, employee: dict) -> str:
    first = employee.get("first_event_at")
    last = employee.get("last_event_at")
    active_span = f"{first}-{last}" if first and last else "нет событий"
    return "\n".join(
        [
            f"Отчет за {report_date.strftime('%d.%m.%Y')}",
            f"{employee.get('name')} ({employee.get('amo_user_id')})",
            f"Часовой пояс: {timezone_name}",
            "",
            f"Непрерывная работа: {format_duration(int(employee.get('continuous_work_seconds') or 0))}",
            f"Рабочие события: {employee.get('activity_events', 0)} ({active_span})",
            f"Завершение задач: {employee.get('task_completed_count', 0)}",
            f"Переносы даты исполнения: {employee.get('task_deadline_changed_count', 0)}",
            f"Уведомлен о бонусной программе: {employee.get('bonus_program_notified_changes_count', 0)}",
            f"Просроченные задачи: {employee.get('overdue_tasks_count', 0)}",
            "",
            "Состав событий:",
            f"Заметки: {employee.get('notes_counted', 0)}",
            f"Входящие звонки: {employee.get('incoming_calls_counted', 0)}",
            f"Исходящие звонки: {employee.get('outgoing_calls_counted', 0)}",
        ]
    )


def format_duration(seconds: int) -> str:
    minutes = seconds // 60
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"
