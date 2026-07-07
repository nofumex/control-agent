import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

from control_agent.config import Config
from control_agent.metrics import (
    EmployeeStats,
    _stats_for_user,
    bonus_program_field_event_type,
    build_daily_report,
    continuous_work_seconds,
    format_duration,
    render_employee_report,
    render_report,
    report_event_types,
)
from control_agent.bot import TelegramBot, fixed_offset_timezone


def test_continuous_work_counts_only_small_gaps():
    assert continuous_work_seconds([0, 60, 600, 1201, 1261], 600) == 60 + 540 + 60


def test_single_event_is_zero_work_time():
    assert continuous_work_seconds([100], 600) == 0


def test_format_duration():
    assert format_duration(0) == "0 мин"
    assert format_duration(59 * 60) == "59 мин"
    assert format_duration(60 * 60) == "1 ч"
    assert format_duration(95 * 60) == "1 ч 35 мин"


def test_translit_for_employee_search():
    assert TelegramBot.normalize(TelegramBot.translit_ru("карепов")) == "karepov"


def test_settings_parsers():
    assert TelegramBot.parse_time("01:30") == (1, 30)
    assert TelegramBot.parse_timezone("GMT+7") == "Etc/GMT-7"
    assert TelegramBot.parse_timezone("МСК+4") == "Etc/GMT-7"
    assert fixed_offset_timezone("-3") == "Etc/GMT+3"


def test_bonus_program_event_type_uses_field_id():
    config = Config(
        tg_bot_token="token",
        admin_id=1,
        amocrm_base_url="https://example.amocrm.ru",
        amocrm_access_token="token",
        database_path=Path("data/test.sqlite3"),
        employee_allowlist_path=Path("data/employee_allowlist.txt"),
        bonus_program_field_id=603464,
    )

    assert bonus_program_field_event_type(603464) == "custom_field_603464_value_changed"
    assert "custom_field_603464_value_changed" in report_event_types(config)
    assert bonus_program_field_event_type(0) is None


def test_stats_count_bonus_program_field_changes_separately():
    class DummyClient:
        def incomplete_tasks_due_to(self, responsible_user_id, complete_till_to):
            return []

    class DummyStore:
        def get_setting(self, key, default=None):
            return default

    config = Config(
        tg_bot_token="token",
        admin_id=1,
        amocrm_base_url="https://example.amocrm.ru",
        amocrm_access_token="token",
        database_path=Path("data/test.sqlite3"),
        employee_allowlist_path=Path("data/employee_allowlist.txt"),
    )
    stats = _stats_for_user(
        client=DummyClient(),
        store=DummyStore(),
        config=config,
        user_id=123,
        name="Manager",
        events=[
            {"id": 1, "type": "custom_field_603464_value_changed", "created_at": 100},
            {"id": 2, "type": "task_completed", "created_at": 160},
            {"id": 3, "type": "custom_field_603464_value_changed", "created_at": 220},
        ],
        day_end_ts=999,
        tz=ZoneInfo("UTC"),
        bonus_program_event_type="custom_field_603464_value_changed",
    )

    assert stats.bonus_program_notified_changes_count == 2
    assert stats.task_completed_count == 1
    assert stats.activity_events == 1


def test_bonus_program_count_is_rendered_in_reports():
    report_date = dt.date(2026, 7, 7)
    employee = {
        "amo_user_id": 123,
        "name": "Manager",
        "continuous_work_seconds": 0,
        "activity_events": 0,
        "task_completed_count": 0,
        "task_deadline_changed_count": 0,
        "bonus_program_notified_changes_count": 4,
        "overdue_tasks_count": 0,
        "notes_counted": 0,
        "incoming_calls_counted": 0,
        "outgoing_calls_counted": 0,
    }

    assert "Уведомлен о бонусной программе: 4" in render_employee_report(report_date, "UTC", employee)
    assert "Уведомлен о бонусной программе: 4" in render_report(
        report_date,
        "UTC",
        [EmployeeStats(amo_user_id=123, name="Manager", bonus_program_notified_changes_count=4)],
    )


def test_build_daily_report_fetches_bonus_field_events_separately():
    class DummyClient:
        def __init__(self):
            self.event_type_calls = []

        def account_datetime_settings(self):
            return {"timezone": "UTC"}

        def users(self):
            return [{"id": 123, "name": "Manager", "email": ""}]

        def events(self, created_at_from, created_at_to, event_types, user_ids):
            event_types = tuple(event_types)
            self.event_type_calls.append(event_types)
            if event_types == ("custom_field_603464_value_changed",):
                return [{"id": 2, "type": "custom_field_603464_value_changed", "created_at": 200, "created_by": 123}]
            return [{"id": 1, "type": "task_completed", "created_at": 100, "created_by": 123}]

        def incomplete_tasks_due_to(self, responsible_user_id, complete_till_to):
            return []

    class DummyStore:
        def __init__(self):
            self.settings = {}

        def get_setting(self, key, default=None):
            return self.settings.get(key, default)

        def set_setting(self, key, value):
            self.settings[key] = value

        def employees(self, active_only=True):
            return [{"amo_user_id": 123, "display_name": "Manager"}]

    config = Config(
        tg_bot_token="token",
        admin_id=1,
        amocrm_base_url="https://example.amocrm.ru",
        amocrm_access_token="token",
        database_path=Path("data/test.sqlite3"),
        employee_allowlist_path=Path("data/employee_allowlist.txt"),
    )
    client = DummyClient()

    _, raw = build_daily_report(client, DummyStore(), config, dt.date(2026, 7, 7))

    assert all(
        not ("custom_field_603464_value_changed" in call and len(call) > 1)
        for call in client.event_type_calls
    )
    assert ("custom_field_603464_value_changed",) in client.event_type_calls
    employee = raw["employees"][0]
    assert employee["task_completed_count"] == 1
    assert employee["bonus_program_notified_changes_count"] == 1
