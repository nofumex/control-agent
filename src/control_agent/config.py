from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    tg_bot_token: str
    admin_id: int
    amocrm_base_url: str
    amocrm_access_token: str
    database_path: Path
    employee_allowlist_path: Path
    amocrm_rps_limit: float = 4.0
    work_session_gap_minutes: int = 10
    incoming_call_min_duration_seconds: int = 30
    outgoing_call_min_duration_seconds: int = 0
    report_build_hour: int = 1
    report_send_hour: int = 9
    report_build_minute: int = 0
    report_send_minute: int = 0
    live_sync_interval_seconds: int = 900
    admin_history_workdays: int = 5
    bonus_program_field_id: int = 603464

    @property
    def work_session_gap_seconds(self) -> int:
        return self.work_session_gap_minutes * 60


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required env var: {name}")
    return value


def load_config() -> Config:
    load_dotenv(dotenv_path=Path(".env"))
    return Config(
        tg_bot_token=_required("TG_BOT_TOKEN"),
        admin_id=int(_required("ADMIN_ID")),
        amocrm_base_url=_required("AMOCRM_BASE_URL").rstrip("/"),
        amocrm_access_token=_required("AMOCRM_ACCESS_TOKEN"),
        database_path=Path(os.getenv("DATABASE_PATH", "data/control_agent.sqlite3")),
        employee_allowlist_path=Path(os.getenv("EMPLOYEE_ALLOWLIST_PATH", "data/employee_allowlist.txt")),
        amocrm_rps_limit=float(os.getenv("AMOCRM_RPS_LIMIT", "4")),
        work_session_gap_minutes=int(os.getenv("WORK_SESSION_GAP_MINUTES", "10")),
        incoming_call_min_duration_seconds=int(os.getenv("INCOMING_CALL_MIN_DURATION_SECONDS", "30")),
        outgoing_call_min_duration_seconds=int(os.getenv("OUTGOING_CALL_MIN_DURATION_SECONDS", "0")),
        report_build_hour=int(os.getenv("REPORT_BUILD_HOUR", "1")),
        report_send_hour=int(os.getenv("REPORT_SEND_HOUR", "9")),
        report_build_minute=int(os.getenv("REPORT_BUILD_MINUTE", "0")),
        report_send_minute=int(os.getenv("REPORT_SEND_MINUTE", "0")),
        live_sync_interval_seconds=int(os.getenv("LIVE_SYNC_INTERVAL_SECONDS", "900")),
        admin_history_workdays=int(os.getenv("ADMIN_HISTORY_WORKDAYS", "5")),
        bonus_program_field_id=int(os.getenv("BONUS_PROGRAM_FIELD_ID", "603464")),
    )
