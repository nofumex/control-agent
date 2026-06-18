from control_agent.metrics import continuous_work_seconds, format_duration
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
