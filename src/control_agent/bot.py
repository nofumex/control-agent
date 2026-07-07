from __future__ import annotations

import datetime as dt
import html
import os
import sys
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import requests
from loguru import logger

from .amocrm import AmoCRMError, ReadOnlyAmoCRMClient
from .config import Config, load_config
from .metrics import REPORT_SNAPSHOT_VERSION, build_daily_report, effective_timezone, render_employee_report
from .storage import Store

logger.remove()
logger.add(
    sys.stderr,
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level:<8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
)
logger.add(
    "logs/control-agent.log",
    level=os.getenv("FILE_LOG_LEVEL", os.getenv("LOG_LEVEL", "INFO")),
    rotation="10 MB",
    retention="14 days",
    encoding="utf-8",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name}:{function}:{line} - {message}",
)

EMPLOYEE_PAGE_SIZE = 20
TG_OFFSET_KEY = "telegram_update_offset"
REPORT_PAGE_SIZE = 5

DEPARTMENT_LABELS = {
    "sales": "Отдел продаж",
    "legal": "Юридический отдел",
    "other": "Без отдела",
}
DEPARTMENT_ORDER = ("sales", "legal", "other")
SALES_EMPLOYEE_IDS = {2328073, 3298921, 7074220, 8476783, 8597539, 13798518}
LEGAL_EMPLOYEE_IDS = {
    2823850,
    2823856,
    6346888,
    6658138,
    7868188,
    8212774,
    8344078,
    8406823,
    9352106,
    10577574,
    12599978,
    13509014,
}
TOP_EXCLUDED_EMPLOYEE_IDS = {13798518}


class TelegramPollingConflict(RuntimeError):
    pass


def fixed_offset_timezone(offset_text: str) -> str:
    if not offset_text:
        offset = 0
    else:
        offset = int(offset_text)
    if not -14 <= offset <= 14:
        raise ValueError("смещение timezone должно быть от -14 до +14")
    if offset == 0:
        return "UTC"
    return f"Etc/GMT{-offset:+d}"


class TelegramBot:
    def __init__(self, config: Config, store: Store, amo: ReadOnlyAmoCRMClient) -> None:
        self.config = config
        self.store = store
        self.amo = amo
        self.base_url = f"https://api.telegram.org/bot{config.tg_bot_token}"
        self.session = requests.Session()
        self.session.trust_env = False

    def api(self, method: str, payload: dict[str, Any] | None = None, attempts: int = 3) -> Any:
        payload = {key: value for key, value in (payload or {}).items() if value is not None}
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = self.session.post(f"{self.base_url}/{method}", json=payload, timeout=60)
                if response.status_code == 409:
                    raise TelegramPollingConflict("another bot instance is already polling this token")
                if not response.ok:
                    raise RuntimeError(f"Telegram {method} failed: {response.status_code} {response.text[:500]}")
                data = response.json()
                if not data.get("ok"):
                    raise RuntimeError(f"Telegram {method} failed: {data}")
                return data.get("result")
            except (requests.RequestException, RuntimeError) as exc:
                last_error = exc
                if attempt < attempts:
                    time.sleep(2 * attempt)
        raise last_error or RuntimeError(f"Telegram {method} failed")

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> None:
        chunks = [text[index : index + 3900] for index in range(0, len(text), 3900)] or [""]
        for index, chunk in enumerate(chunks):
            self.api(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True,
                    "reply_markup": reply_markup if index == len(chunks) - 1 else None,
                },
            )

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self.api("answerCallbackQuery", {"callback_query_id": callback_id, "text": text}, attempts=1)
        except Exception as exc:
            logger.debug("answerCallbackQuery failed: {}", exc)

    def edit_message(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
    ) -> bool:
        if not message_id or len(text) > 3900:
            return False
        try:
            self.api(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True,
                    "reply_markup": reply_markup,
                },
                attempts=1,
            )
            return True
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.debug("editMessageText failed: {}", exc)
            return False

    def send_panel(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        message_id: int = 0,
        parse_mode: str | None = "HTML",
    ) -> None:
        if not self.edit_message(chat_id, message_id, text, reply_markup, parse_mode):
            self.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)

    def get_updates(self) -> list[dict[str, Any]]:
        offset = int(self.store.get_setting(TG_OFFSET_KEY, "0") or "0")
        response = self.session.get(
            f"{self.base_url}/getUpdates",
            params={"timeout": 30, "offset": offset},
            timeout=45,
        )
        if response.status_code == 409:
            raise TelegramPollingConflict("another bot instance is already polling this token")
        response.raise_for_status()
        updates = response.json().get("result") or []
        if updates:
            self.store.set_setting(TG_OFFSET_KEY, str(int(updates[-1]["update_id"]) + 1))
        return updates

    def drop_pending_updates(self) -> None:
        skipped = 0
        while True:
            offset = int(self.store.get_setting(TG_OFFSET_KEY, "0") or "0")
            response = self.session.get(
                f"{self.base_url}/getUpdates",
                params={"timeout": 0, "offset": offset, "limit": 100},
                timeout=15,
            )
            if response.status_code == 409:
                raise TelegramPollingConflict("another bot instance is already polling this token")
            response.raise_for_status()
            updates = response.json().get("result") or []
            if not updates:
                break
            skipped += len(updates)
            self.store.set_setting(TG_OFFSET_KEY, str(int(updates[-1]["update_id"]) + 1))
            if len(updates) < 100:
                break
        if skipped:
            logger.info("Skipped pending Telegram updates on startup: {}", skipped)

    def run(self) -> None:
        self.api("deleteWebhook", {}, attempts=1)
        self.drop_pending_updates()
        self.start_sync_thread()
        logger.info("control-agent started. Open Telegram and send /start to the bot.")
        while True:
            try:
                self.scheduler_tick()
                for update in self.get_updates():
                    self.handle_update(update)
            except KeyboardInterrupt:
                raise
            except TelegramPollingConflict:
                logger.error(
                    "Telegram token is already used by another running bot. "
                    "Use a separate TG_BOT_TOKEN for control-agent or stop the other bot first."
                )
                return
            except Exception as exc:
                logger.warning("Telegram loop error: {}", exc)
                time.sleep(5)

    def start_sync_thread(self) -> None:
        thread = threading.Thread(target=self.sync_worker, name="crm-report-sync", daemon=True)
        thread.start()
        logger.info("CRM report sync thread started")

    def sync_worker(self) -> None:
        sync_store = Store(self.config.database_path)
        sync_amo = ReadOnlyAmoCRMClient(self.config.amocrm_base_url, self.config.amocrm_access_token, self.config.amocrm_rps_limit)
        sync_bot = TelegramBot(self.config, sync_store, sync_amo)
        try:
            sync_bot.sync_live_reports(force=False, startup=True)
            while True:
                time.sleep(10)
                sync_bot.sync_live_reports(force=False)
        except Exception as exc:
            logger.exception("CRM report sync worker stopped: {}", exc)
        finally:
            sync_store.close()

    def sync_live_reports(self, force: bool = False, startup: bool = False) -> None:
        now_ts = int(time.time())
        last_ts = int(self.store.get_setting("live_sync_last_at", "0") or "0")
        if not force and now_ts - last_ts < self.config.live_sync_interval_seconds:
            return

        dates = self.sync_dates_for_admin()
        logger.info("CRM report sync started: {} mode={}", ", ".join(day.isoformat() for day in dates), "startup" if startup else "interval")
        plan = []
        for index, day in enumerate(dates):
            existing = self.store.report(day.isoformat())
            planned = force or index == 0 or existing is None
            if startup and index > 0 and existing is not None:
                planned = False
            plan.append(f"{day.isoformat()}={'build' if planned else 'skip'}")
        logger.info("CRM report sync plan: {}", ", ".join(plan))
        for index, report_date in enumerate(dates):
            existing = self.store.report(report_date.isoformat())
            should_build = force or index == 0 or existing is None
            if startup and index > 0 and existing is not None:
                should_build = False
            if not should_build:
                logger.info("CRM report sync skip {} existing={}", report_date, bool(existing))
                continue
            try:
                self.build_and_save_report(report_date)
                logger.info("CRM report synced for {}", report_date)
            except Exception as exc:
                logger.exception("CRM report sync failed for {}: {}", report_date, exc)
        self.store.set_setting("live_sync_last_at", str(now_ts))
        self.store.set_setting("live_sync_next_at", str(now_ts + self.config.live_sync_interval_seconds))

    def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        callback = update.get("callback_query") or {}
        user = message.get("from") or callback.get("from") or {}
        from_id = int(user.get("id") or 0)

        if callback:
            self.answer_callback(str(callback.get("id") or ""))
            data = str(callback.get("data") or "")
            callback_message = callback.get("message") or {}
            chat_id = int(callback_message.get("chat", {}).get("id") or from_id)
            message_id = int(callback_message.get("message_id") or 0)
            self.handle_callback(from_id, chat_id, message_id, data)
            return

        if not message:
            return
        chat_id = int(message.get("chat", {}).get("id") or from_id)
        username = str(user.get("username") or "").strip()
        self.activate_pending_manager(from_id, username)
        text = str(message.get("text") or "").strip()
        if not text:
            return
        self.handle_command(from_id, chat_id, text)

    def handle_command(self, from_id: int, chat_id: int, text: str) -> None:
        if self.handle_pending_setting_input(from_id, chat_id, text):
            return
        if self.handle_pending_manager_input(from_id, chat_id, text):
            return

        command, *args = text.split()
        command = command.split("@", 1)[0].lower()
        logger.info("Telegram command: user={} chat={} command={} args={}", from_id, chat_id, command, " ".join(args))

        manager_commands = {"/start", "/help", "/today", "/yesterday", "/date", "/employees", "/timezone", "/top"}
        admin_commands = {
            "/admin",
            "/managers",
            "/add_manager",
            "/remove_manager",
            "/add_employee",
            "/remove_employee",
            "/sync_employees",
            "/build_report",
            "/send_report",
        }

        if command in admin_commands and not self.is_admin(from_id):
            self.send_message(chat_id, "Эта команда доступна только разработчику.")
            return
        if command in manager_commands and not self.has_report_access(from_id):
            self.send_message(chat_id, "Нет доступа. Руководителя добавляет разработчик через /admin.")
            return

        try:
            if command in ("/start", "/help"):
                self.send_main_dashboard(chat_id, from_id)
            elif command == "/admin":
                self.send_admin_dashboard(chat_id)
            elif command == "/employees":
                if self.is_admin(from_id):
                    self.send_employees_dashboard(chat_id)
                else:
                    self.send_employee_list_dashboard(chat_id)
            elif command == "/managers":
                self.send_message(chat_id, self.managers_text())
            elif command == "/add_manager":
                self.add_manager(chat_id, args)
            elif command == "/remove_manager":
                self.remove_manager(chat_id, args)
            elif command == "/add_employee":
                self.add_employee_command(chat_id, args)
            elif command == "/remove_employee":
                self.remove_employee_command(chat_id, args)
            elif command == "/sync_employees":
                self.send_employee_sync_menu(chat_id, page=0)
            elif command == "/today":
                report_date = self.default_report_date(from_id)
                if args:
                    self.send_employee_search_results(chat_id, from_id, report_date, " ".join(args))
                else:
                    self.send_report_department_list(chat_id, from_id, report_date)
            elif command == "/yesterday":
                self.send_report_department_list(chat_id, from_id, self.previous_workday(self.current_account_date()))
            elif command == "/date":
                if not args:
                    self.send_message(chat_id, "Формат: /date YYYY-MM-DD")
                else:
                    report_date = dt.date.fromisoformat(args[0])
                    if len(args) > 1:
                        self.send_employee_search_results(chat_id, from_id, report_date, " ".join(args[1:]))
                    else:
                        self.send_report_department_list(chat_id, from_id, report_date)
            elif command == "/timezone":
                self.send_message(chat_id, self.timezone_text())
            elif command == "/top":
                self.send_top_dashboard(chat_id, from_id)
            elif command == "/build_report":
                if not args:
                    self.send_message(chat_id, "Формат: /build_report YYYY-MM-DD")
                else:
                    self.send_message(chat_id, self.build_and_save_report(dt.date.fromisoformat(args[0])))
            elif command == "/send_report":
                if not args:
                    self.send_message(chat_id, "Формат: /send_report YYYY-MM-DD")
                else:
                    sent = self.send_saved_report_to_managers(dt.date.fromisoformat(args[0]), force=True)
                    self.send_message(chat_id, f"Отправлено руководителям: {sent}")
            else:
                self.send_message(chat_id, self.help_text())
        except Exception as exc:
            logger.exception("Command failed: {}", command)
            self.send_message(chat_id, f"Ошибка: {exc}")

    def handle_callback(self, from_id: int, chat_id: int, message_id: int, data: str) -> None:
        logger.info("Telegram callback: user={} chat={} data={}", from_id, chat_id, data)
        admin_only = data.startswith(("admin:", "emp:", "mgr:", "users:", "settings:"))
        if admin_only and not self.is_admin(from_id):
            self.send_panel(chat_id, "Эта панель доступна только разработчику.", self.back_home_markup(), message_id)
            return
        if not admin_only and not self.has_report_access(from_id):
            self.send_panel(chat_id, "Нет доступа. Руководителя добавляет разработчик через /admin.", None, message_id)
            return
        try:
            if data == "main":
                self.send_main_dashboard(chat_id, from_id, message_id)
            elif data == "reports:main":
                self.send_reports_dashboard(chat_id, from_id, message_id)
            elif data.startswith("report:dept:"):
                parts = data.split(":")
                report_date = dt.date.fromisoformat(parts[2])
                department_key = parts[3] if len(parts) > 3 else "all"
                page = int(parts[4]) if len(parts) > 4 else 0
                self.send_employee_report_list(chat_id, from_id, report_date, message_id, department_key=department_key, page=page)
            elif data.startswith("report:list:"):
                parts = data.split(":")
                report_date = dt.date.fromisoformat(parts[2])
                if len(parts) > 4:
                    self.send_employee_report_list(chat_id, from_id, report_date, message_id, department_key=parts[3], page=int(parts[4]))
                else:
                    page = int(parts[3]) if len(parts) > 3 else 0
                    self.send_report_department_list(chat_id, from_id, report_date, message_id, page=page)
            elif data.startswith("report:emp:"):
                parts = data.split(":")
                date_text = parts[2]
                user_id_text = parts[3]
                department_key = parts[4] if len(parts) > 4 else ""
                page = int(parts[5]) if len(parts) > 5 else 0
                self.send_employee_report_panel(chat_id, from_id, dt.date.fromisoformat(date_text), int(user_id_text), message_id, department_key=department_key, page=page)
            elif data == "employees:view":
                self.send_employee_list_dashboard(chat_id, message_id)
            elif data == "reports:help_date":
                self.send_panel(
                    chat_id,
                    self.screen("Отчет за дату", "Чтобы получить отчет за конкретный день, отправьте команду:\n/date YYYY-MM-DD\n\nНапример:\n/date 2026-06-18"),
                    self.back_reports_markup(),
                    message_id,
                )
            elif data == "admin:panel":
                self.send_admin_dashboard(chat_id, message_id)
            elif data == "admin:managers":
                self.send_managers_dashboard(chat_id, message_id)
            elif data == "mgr:add":
                self.ask_manager_value(chat_id, from_id, message_id)
            elif data.startswith("mgr:remove_page:"):
                self.send_remove_manager_menu(chat_id, message_id, int(data.rsplit(":", 1)[1]))
            elif data.startswith("mgr:remove:"):
                self.remove_manager_from_button(chat_id, int(data.rsplit(":", 1)[1]), message_id)
            elif data == "admin:employees":
                self.send_employees_dashboard(chat_id, message_id)
            elif data == "admin:settings":
                self.send_settings_dashboard(chat_id, message_id)
            elif data == "settings:timezone":
                self.ask_setting_value(chat_id, from_id, "timezone", message_id)
            elif data == "settings:build_time":
                self.ask_setting_value(chat_id, from_id, "build_time", message_id)
            elif data == "settings:send_time":
                self.ask_setting_value(chat_id, from_id, "send_time", message_id)
            elif data == "settings:gap":
                self.ask_setting_value(chat_id, from_id, "gap", message_id)
            elif data == "settings:incoming":
                self.ask_setting_value(chat_id, from_id, "incoming", message_id)
            elif data.startswith("emp:sync:"):
                self.send_employee_sync_menu(chat_id, int(data.rsplit(":", 1)[1]), message_id)
            elif data.startswith("emp:remove_page:"):
                self.send_remove_employee_menu(chat_id, int(data.rsplit(":", 1)[1]), message_id)
            elif data.startswith("emp:add:"):
                result = self.add_employee_from_button(int(data.rsplit(":", 1)[1]))
                self.send_employee_sync_menu(chat_id, page=0, message_id=message_id, notice=result)
            elif data.startswith("emp:disable:"):
                amo_user_id = int(data.rsplit(":", 1)[1])
                row = self.store.employee(amo_user_id)
                self.store.remove_employee(amo_user_id)
                label = row["display_name"] if row else ""
                notice = f"Сотрудник выключен из отслеживания: {label} {amo_user_id}".strip()
                self.send_employees_dashboard(chat_id, message_id, notice=notice)
            elif data == "admin:timezone":
                self.send_settings_dashboard(chat_id, message_id)
            elif data == "report:yesterday":
                self.send_report_department_list(chat_id, from_id, self.previous_workday(self.current_account_date()), message_id)
            elif data == "report:today":
                self.send_report_department_list(chat_id, from_id, self.default_report_date(from_id), message_id)
        except Exception as exc:
            logger.exception("Callback failed: {}", data)
            self.send_message(chat_id, f"Ошибка: {exc}")

    def is_admin(self, tg_id: int) -> bool:
        return tg_id == self.config.admin_id

    def has_report_access(self, tg_id: int) -> bool:
        return self.is_admin(tg_id) or self.store.is_manager(tg_id)

    def setting_int(self, key: str, default: int) -> int:
        value = self.store.get_setting(key)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            return default

    def setting_timezone(self) -> str:
        return self.store.get_setting("timezone") or self.store.get_setting("account_timezone_cache") or "Asia/Krasnoyarsk"

    def report_build_hour(self) -> int:
        return self.setting_int("report_build_hour", self.config.report_build_hour)

    def report_build_minute(self) -> int:
        return self.setting_int("report_build_minute", self.config.report_build_minute)

    def report_send_hour(self) -> int:
        return self.setting_int("report_send_hour", self.config.report_send_hour)

    def report_send_minute(self) -> int:
        return self.setting_int("report_send_minute", self.config.report_send_minute)

    def work_gap_minutes(self) -> int:
        return self.setting_int("work_session_gap_minutes", self.config.work_session_gap_minutes)

    def incoming_call_min_seconds(self) -> int:
        return self.setting_int("incoming_call_min_duration_seconds", self.config.incoming_call_min_duration_seconds)

    @staticmethod
    def is_workday(day: dt.date) -> bool:
        return day.weekday() < 5

    def previous_workday(self, day: dt.date) -> dt.date:
        current = day - dt.timedelta(days=1)
        while not self.is_workday(current):
            current -= dt.timedelta(days=1)
        return current

    def workday_history(self, today: dt.date | None = None, count: int | None = None) -> list[dt.date]:
        today = today or self.current_account_date()
        count = count or self.config.admin_history_workdays
        days: list[dt.date] = []
        current = today
        while len(days) < count:
            current = self.previous_workday(current)
            days.append(current)
        return days

    def sync_dates_for_admin(self) -> list[dt.date]:
        today = self.current_account_date()
        return [today] + self.workday_history(today, self.config.admin_history_workdays)

    def user_can_view_date(self, tg_id: int, report_date: dt.date) -> bool:
        if self.is_admin(tg_id):
            return report_date in self.sync_dates_for_admin()
        latest_manager_date = self.previous_workday(self.current_account_date())
        return report_date <= latest_manager_date and self.store.report(report_date.isoformat()) is not None

    def default_report_date(self, tg_id: int) -> dt.date:
        return self.current_account_date() if self.is_admin(tg_id) else self.previous_workday(self.current_account_date())

    def next_allowed_workday(self, tg_id: int, report_date: dt.date) -> dt.date | None:
        current = report_date
        limit = self.current_account_date() if self.is_admin(tg_id) else self.previous_workday(self.current_account_date())
        while True:
            current += dt.timedelta(days=1)
            while not self.is_workday(current):
                current += dt.timedelta(days=1)
            if current > limit:
                return None
            if self.user_can_view_date(tg_id, current):
                return current

    def previous_allowed_workday(self, tg_id: int, report_date: dt.date) -> dt.date | None:
        current = self.previous_workday(report_date)
        for _ in range(30):
            if self.user_can_view_date(tg_id, current):
                return current
            current = self.previous_workday(current)
        return None

    def fmt_dt(self, timestamp: int | str | None) -> str:
        if not timestamp:
            return "нет"
        timezone = ZoneInfo(self.setting_timezone())
        return dt.datetime.fromtimestamp(int(timestamp), tz=timezone).strftime("%d.%m.%Y %H:%M:%S")

    @staticmethod
    def normalize(value: Any) -> str:
        text = str(value or "").lower().replace("ё", "е")
        return "".join(ch for ch in text if ch.isalnum())

    @staticmethod
    def translit_ru(value: str) -> str:
        mapping = {
            "а": "a",
            "б": "b",
            "в": "v",
            "г": "g",
            "д": "d",
            "е": "e",
            "ж": "zh",
            "з": "z",
            "и": "i",
            "й": "y",
            "к": "k",
            "л": "l",
            "м": "m",
            "н": "n",
            "о": "o",
            "п": "p",
            "р": "r",
            "с": "s",
            "т": "t",
            "у": "u",
            "ф": "f",
            "х": "h",
            "ц": "c",
            "ч": "ch",
            "ш": "sh",
            "щ": "sch",
            "ы": "y",
            "э": "e",
            "ю": "yu",
            "я": "ya",
            "ь": "",
            "ъ": "",
        }
        return "".join(mapping.get(ch, ch) for ch in value.lower().replace("ё", "e"))

    def employee_lookup(self) -> dict[int, dict[str, Any]]:
        users, _, _ = self.candidate_amo_users()
        return {int(user["id"]): user for user in users}

    def search_employees(self, query: str) -> list[dict[str, Any]]:
        needle = self.normalize(query)
        needle_translit = self.normalize(self.translit_ru(str(query or "")))
        rows = self.store.employees(active_only=True)
        if not str(query or "").strip():
            return rows
        if not needle:
            return []
        users = self.employee_lookup()
        matches: list[dict[str, Any]] = []
        for row in rows:
            user = users.get(int(row["amo_user_id"]), {})
            haystack = self.normalize(
                " ".join(
                    [
                        str(row["amo_user_id"]),
                        row.get("display_name") or "",
                        user.get("name") or "",
                        user.get("email") or "",
                    ]
                )
            )
            if needle in haystack or (needle_translit and needle_translit in haystack):
                matches.append(row)
        return matches

    @staticmethod
    def h(value: Any) -> str:
        return html.escape(str(value), quote=False)

    @staticmethod
    def screen(title: str, body: str) -> str:
        return f"<b>{html.escape(title, quote=False)}</b>\n━━━━━━━━━━━━━━\n{body}"

    def send_main_dashboard(self, chat_id: int, from_id: int, message_id: int = 0) -> None:
        employees = self.store.employees(active_only=True)
        managers = self.store.managers()
        role = "Разработчик" if self.is_admin(from_id) else "Руководитель"
        latest = self.store.latest_report()
        last_sync = self.fmt_dt(self.store.get_setting("live_sync_last_at"))
        next_sync = self.fmt_dt(self.store.get_setting("live_sync_next_at"))
        tz = self.setting_timezone()
        admin_sync_block = ""
        if self.is_admin(from_id):
            admin_sync_block = (
                f"<b>Последний sync:</b> {self.h(last_sync)}\n"
                f"<b>Следующий sync:</b> {self.h(next_sync)}\n"
                f"<b>Live-синхронизация:</b> каждые {self.config.live_sync_interval_seconds // 60} мин\n"
            )
        body = (
            f"<b>Роль:</b> {self.h(role)}\n"
            f"<b>Сотрудников в контроле:</b> {len(employees)}\n"
            + (f"<b>Руководителей с доступом:</b> {len(managers)}\n" if self.is_admin(from_id) else "")
            + f"<b>Часовой пояс отчетов:</b> {self.h(tz)}\n"
            + f"<b>Автоотчет:</b> сбор {self.report_build_hour():02d}:{self.report_build_minute():02d}, "
            + f"отправка {self.report_send_hour():02d}:{self.report_send_minute():02d}\n"
            + f"<b>Последний snapshot:</b> {self.h(latest['report_date'] if latest else 'нет')}\n"
            + admin_sync_block
            + "\n"
            "Выберите раздел ниже. CRM используется только на чтение."
        )
        rows = [
            [
                {"text": "Отчеты", "callback_data": "reports:main"},
                {"text": "Сотрудники", "callback_data": "admin:employees" if self.is_admin(from_id) else "employees:view"},
            ],
        ]
        if self.is_admin(from_id):
            rows.extend(
                [
                    [
                        {"text": "Админ-панель", "callback_data": "admin:panel"},
                        {"text": "Настройки", "callback_data": "admin:settings"},
                    ],
                    [
                        {"text": "Руководители", "callback_data": "admin:managers"},
                    ],
                ]
            )
        self.send_panel(chat_id, self.screen("Control Agent", body), {"inline_keyboard": rows}, message_id)

    def send_admin_dashboard(self, chat_id: int, message_id: int = 0) -> None:
        employees = self.store.employees(active_only=True)
        managers = self.store.managers()
        addable, _, vanished = self.employee_sync_state()
        body = (
            f"<b>Активные сотрудники:</b> {len(employees)}\n"
            f"<b>Руководители:</b> {len(managers)}\n"
            f"<b>Можно добавить по allowlist:</b> {len(addable)}\n"
            f"<b>Нужно проверить отсутствующих:</b> {len(vanished)}\n\n"
            "Здесь настраивается доступ и список сотрудников. ADMIN_ID не является руководителем автоматически для других людей."
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "Сотрудники", "callback_data": "admin:employees"},
                    {"text": "Руководители", "callback_data": "admin:managers"},
                ],
                [
                    {"text": "Сверить с amoCRM", "callback_data": "emp:sync:0"},
                    {"text": "Удалить из контроля", "callback_data": "emp:remove_page:0"},
                ],
                [
                    {"text": "Настройки", "callback_data": "admin:settings"},
                ],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen("Админ-панель", body), keyboard, message_id)

    def send_reports_dashboard(self, chat_id: int, from_id: int, message_id: int = 0) -> None:
        self.send_report_department_list(chat_id, from_id, self.default_report_date(from_id), message_id)

    def ensure_report_snapshot(self, report_date: dt.date, from_id: int) -> dict[str, Any] | None:
        raw = self.store.report_raw(report_date.isoformat())
        if raw and int(raw.get("snapshot_version") or 0) >= REPORT_SNAPSHOT_VERSION:
            return raw
        if raw:
            logger.info("report snapshot {} is stale, rebuilding", report_date)
            try:
                self.build_and_save_report(report_date)
                return self.store.report_raw(report_date.isoformat())
            except Exception:
                logger.exception("failed to rebuild stale snapshot for {}", report_date)
                return raw
        return None

    def department_key_for_employee(self, employee: dict[str, Any]) -> str:
        amo_user_id = int(employee.get("amo_user_id") or 0)
        if amo_user_id in SALES_EMPLOYEE_IDS:
            return "sales"
        if amo_user_id in LEGAL_EMPLOYEE_IDS:
            return "legal"
        return "other"

    def report_department_groups(self, employees: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        groups = {key: [] for key in DEPARTMENT_ORDER}
        for employee in employees:
            groups.setdefault(self.department_key_for_employee(employee), []).append(employee)
        for key in groups:
            groups[key] = sorted(groups[key], key=lambda item: str(item.get("name") or "").lower())
        return groups

    def send_report_department_list(self, chat_id: int, from_id: int, report_date: dt.date, message_id: int = 0, page: int = 0) -> None:
        if not self.user_can_view_date(from_id, report_date):
            body = (
                "Этот отчет недоступен.\n\n"
                "Руководителям доступны только уже сформированные отчеты за прошлые рабочие дни. "
                "Сегодняшний live-отчет видит только админ."
            )
            self.send_panel(chat_id, self.screen("Отчеты", self.h(body)), self.back_home_markup(), message_id)
            return

        raw = self.ensure_report_snapshot(report_date, from_id)
        employees = raw.get("employees", []) if raw else []
        if raw is None:
            body = (
                "Snapshot за эту дату еще формируется.\n\n"
                f"<b>Последнее формирование:</b> {self.h(self.fmt_dt(self.store.get_setting('live_sync_last_at')))}\n"
                f"<b>Следующее формирование:</b> {self.h(self.fmt_dt(self.store.get_setting('live_sync_next_at')))}"
            )
            self.send_panel(chat_id, self.screen("Отчеты", body), self.back_home_markup(), message_id)
            return

        departments = self.report_department_groups(employees)
        rows: list[list[dict[str, str]]] = []
        for key in DEPARTMENT_ORDER:
            count = len(departments.get(key, []))
            if count:
                rows.append([{"text": f"{DEPARTMENT_LABELS[key]} ({count})", "callback_data": f"report:dept:{report_date.isoformat()}:{key}:0"}])
        rows.append([{"text": "Главное меню", "callback_data": "main"}])
        body = (
            f"<b>Сотрудников:</b> {len(employees)}\n"
            "Выберите отдел, затем сотрудника."
        )
        self.send_panel(chat_id, self.screen("Отчеты", body), {"inline_keyboard": rows}, message_id)

    def send_employee_report_list(
        self,
        chat_id: int,
        from_id: int,
        report_date: dt.date,
        message_id: int = 0,
        department_key: str = "all",
        page: int = 0,
    ) -> None:
        if not self.user_can_view_date(from_id, report_date):
            body = (
                "Этот отчет недоступен.\n\n"
                "Руководителям доступны только уже сформированные отчеты за прошлые рабочие дни. "
                "Сегодняшний live-отчет видит только админ."
            )
            self.send_panel(chat_id, self.screen("Отчеты", self.h(body)), self.back_home_markup(), message_id)
            return

        raw = self.ensure_report_snapshot(report_date, from_id)
        employees = raw.get("employees", []) if raw else []
        if raw is None:
            body = (
                "Snapshot за эту дату еще формируется.\n\n"
                f"<b>Последнее формирование:</b> {self.h(self.fmt_dt(self.store.get_setting('live_sync_last_at')))}\n"
                f"<b>Следующее формирование:</b> {self.h(self.fmt_dt(self.store.get_setting('live_sync_next_at')))}"
            )
            self.send_panel(chat_id, self.screen("Отчеты", body), self.back_home_markup(), message_id)
            return
        if department_key != "all":
            employees = self.report_department_groups(employees).get(department_key, [])
        buttons = [
            {
                "text": employee.get("name") or str(employee.get("amo_user_id")),
                "callback_data": f"report:emp:{report_date.isoformat()}:{employee.get('amo_user_id')}:{department_key}:{page}",
            }
            for employee in sorted(employees, key=lambda item: str(item.get("name") or "").lower())
        ]
        title = DEPARTMENT_LABELS.get(department_key, "Все сотрудники")
        body = (
            f"<b>Отдел:</b> {self.h(title)}\n"
            f"<b>Сотрудников:</b> {len(buttons)}\n"
            "Выберите сотрудника, чтобы открыть его отчет."
        )
        self.send_panel(chat_id, self.screen("Отчеты", body), self.employee_report_list_markup(buttons, report_date, department_key, page), message_id)

    def send_employee_search_results(self, chat_id: int, from_id: int, report_date: dt.date, query: str, message_id: int = 0) -> None:
        if not self.user_can_view_date(from_id, report_date):
            self.send_panel(chat_id, self.screen("Поиск сотрудника", "Эта дата недоступна."), self.back_home_markup(), message_id)
            return
        matches = self.search_employees(query)
        buttons = [
            {
                "text": f"{row['display_name'] or row['amo_user_id']} {row['amo_user_id']}",
                "callback_data": f"report:emp:{report_date.isoformat()}:{row['amo_user_id']}",
            }
            for row in matches[:20]
        ]
        if matches:
            body = (
                f"<b>Запрос:</b> {self.h(query)}\n"
                f"<b>Найдено:</b> {len(matches)}\n\n"
                "Нажмите на сотрудника, отчет которого хотите открыть."
            )
        else:
            body = f"По запросу <b>{self.h(query)}</b> ничего не найдено."
        keyboard = {"inline_keyboard": [[button] for button in buttons]}
        keyboard["inline_keyboard"].extend(
            [
                [{"text": "Все сотрудники за дату", "callback_data": f"report:list:{report_date.isoformat()}"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        )
        self.send_panel(chat_id, self.screen("Поиск сотрудника", body), keyboard, message_id)

    @staticmethod
    def productivity_score(employee: dict[str, Any]) -> float:
        work_hours = int(employee.get("continuous_work_seconds") or 0) / 3600
        completed = int(employee.get("task_completed_count") or 0)
        deadline_changes = int(employee.get("task_deadline_changed_count") or 0)
        overdue = int(employee.get("overdue_tasks_count") or 0)
        activity = int(employee.get("activity_events") or 0)
        incoming = int(employee.get("incoming_calls_counted") or 0)
        outgoing = int(employee.get("outgoing_calls_counted") or 0)
        notes = int(employee.get("notes_counted") or 0)

        output = completed * 3.0 + incoming * 5.0 + outgoing * 3.0 + notes * 1.5 + activity * 0.45
        focus = min(work_hours, 4.0) * 6.0
        penalties = overdue * 1.2 + deadline_changes * 0.7
        return max(0.0, output + focus - penalties)

    def top_period_dates(self, today: dt.date | None = None) -> list[dt.date]:
        today = today or self.current_account_date()
        if today.weekday() == 0:
            dates: list[dt.date] = []
            current = today
            while len(dates) < 5:
                current = self.previous_workday(current)
                dates.append(current)
            return list(reversed(dates))
        start = today - dt.timedelta(days=today.weekday())
        dates: list[dt.date] = []
        current = start
        limit = self.previous_workday(today)
        while current <= limit:
            if self.is_workday(current):
                dates.append(current)
            current += dt.timedelta(days=1)
        return dates

    @staticmethod
    def merge_employee_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        base = dict(rows[0])
        base["continuous_work_seconds"] = sum(int(item.get("continuous_work_seconds") or 0) for item in rows)
        base["activity_events"] = sum(int(item.get("activity_events") or 0) for item in rows)
        base["task_completed_count"] = sum(int(item.get("task_completed_count") or 0) for item in rows)
        base["task_deadline_changed_count"] = sum(int(item.get("task_deadline_changed_count") or 0) for item in rows)
        base["bonus_program_notified_changes_count"] = sum(int(item.get("bonus_program_notified_changes_count") or 0) for item in rows)
        base["overdue_tasks_count"] = max(int(item.get("overdue_tasks_count") or 0) for item in rows)
        base["incoming_calls_counted"] = sum(int(item.get("incoming_calls_counted") or 0) for item in rows)
        base["outgoing_calls_counted"] = sum(int(item.get("outgoing_calls_counted") or 0) for item in rows)
        base["notes_counted"] = sum(int(item.get("notes_counted") or 0) for item in rows)
        return base

    def aggregate_top_employees(self, from_id: int, dates: list[dt.date]) -> list[dict[str, Any]]:
        by_user_id: dict[int, list[dict[str, Any]]] = {}
        for report_date in dates:
            if not self.user_can_view_date(from_id, report_date):
                continue
            raw = self.ensure_report_snapshot(report_date, from_id)
            if not raw:
                continue
            for employee in raw.get("employees", []):
                user_id = int(employee.get("amo_user_id") or 0)
                by_user_id.setdefault(user_id, []).append(employee)
        return [self.merge_employee_stats(rows) for rows in by_user_id.values() if rows]

    def send_top_dashboard(self, chat_id: int, from_id: int, message_id: int = 0) -> None:
        dates = self.top_period_dates()
        employees = self.aggregate_top_employees(from_id, dates)
        if not dates or not employees:
            self.send_panel(chat_id, self.screen("Топ продуктивности", "Нет готовых данных для этого периода."), self.back_home_markup(), message_id)
            return

        groups = self.report_department_groups(employees)
        lines = [
            f"Период: {dates[0].strftime('%d.%m.%Y')} - {dates[-1].strftime('%d.%m.%Y')}",
            f"Рабочих дней: {len(dates)}",
            "Коэффициент учитывает суммарную результативность, фокус непрерывной работы и штраф за просрочки/переносы.",
        ]
        for department_key in ("sales", "legal"):
            employees = [
                employee
                for employee in groups.get(department_key, [])
                if int(employee.get("amo_user_id") or 0) not in TOP_EXCLUDED_EMPLOYEE_IDS
            ]
            if not employees:
                continue
            ranked = sorted(employees, key=self.productivity_score, reverse=True)
            lines.append("")
            lines.append(f"{DEPARTMENT_LABELS[department_key]} ({len(ranked)})")
            for index, employee in enumerate(ranked, start=1):
                score = self.productivity_score(employee)
                lines.append(
                    f"{index}. {employee.get('name')} - {score:.1f} "
                    f"(задачи {int(employee.get('task_completed_count') or 0)}, "
                    f"работа {int(employee.get('continuous_work_seconds') or 0) // 60} мин, "
                    f"просрочки {int(employee.get('overdue_tasks_count') or 0)})"
                )
        self.send_panel(chat_id, self.screen("Топ продуктивности", self.h("\n".join(lines))), self.back_home_markup(), message_id)

    def send_employee_report_panel(
        self,
        chat_id: int,
        from_id: int,
        report_date: dt.date,
        amo_user_id: int,
        message_id: int = 0,
        department_key: str = "",
        page: int = 0,
    ) -> None:
        if not self.user_can_view_date(from_id, report_date):
            self.send_panel(chat_id, self.screen("Отчет сотрудника", "Эта дата недоступна."), self.back_home_markup(), message_id)
            return
        raw = self.ensure_report_snapshot(report_date, from_id)
        if not raw:
            self.send_panel(chat_id, self.screen("Отчет сотрудника", "Отчет еще не сформирован."), self.back_reports_markup(), message_id)
            return
        employee = next((item for item in raw.get("employees", []) if int(item.get("amo_user_id") or 0) == amo_user_id), None)
        if not employee:
            self.send_panel(chat_id, self.screen("Отчет сотрудника", "Сотрудник не найден в отчете за эту дату."), self.back_reports_markup(), message_id)
            return
        if not department_key:
            department_key = self.department_key_for_employee(employee)
        report_text = render_employee_report(report_date, raw.get("timezone") or "UTC", employee)
        self.send_panel(
            chat_id,
            self.screen("Отчет сотрудника", self.h(report_text)),
            self.employee_report_nav_markup(from_id, report_date, amo_user_id, department_key, page),
            message_id,
        )

    def send_employees_dashboard(self, chat_id: int, message_id: int = 0, notice: str = "") -> None:
        rows = self.store.employees(active_only=True)
        addable, _, vanished = self.employee_sync_state()
        preview = "\n".join(f"• {self.h(row['display_name'] or row['amo_user_id'])} <code>{row['amo_user_id']}</code>" for row in rows)
        if not preview:
            preview = "Сотрудники пока не выбраны."
        body = (
            (f"<b>{self.h(notice)}</b>\n\n" if notice else "")
            + f"<b>Активно:</b> {len(rows)}\n"
            + f"<b>К добавлению:</b> {len(addable)}\n"
            + f"<b>Отсутствуют в amoCRM/allowlist:</b> {len(vanished)}\n\n"
            + preview
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "Сверить с amoCRM", "callback_data": "emp:sync:0"},
                    {"text": "Удалить", "callback_data": "emp:remove_page:0"},
                ],
                [{"text": "Админ-панель", "callback_data": "admin:panel"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen("Сотрудники", body), keyboard, message_id)

    def send_employee_list_dashboard(self, chat_id: int, message_id: int = 0) -> None:
        rows = self.store.employees(active_only=True)
        preview = "\n".join(
            f"• {self.h(row['display_name'] or row['amo_user_id'])} <code>{row['amo_user_id']}</code>"
            for row in rows
        )
        body = (
            f"<b>Сотрудников в отчетах:</b> {len(rows)}\n\n"
            f"{preview or 'Сотрудники пока не выбраны.'}\n\n"
            "Изменять список может только разработчик в админ-панели."
        )
        keyboard = {
            "inline_keyboard": [
                [{"text": "Отчеты", "callback_data": "reports:main"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen("Сотрудники", body), keyboard, message_id)

    def send_managers_dashboard(self, chat_id: int, message_id: int = 0) -> None:
        rows = self.store.managers()
        pending = self.store.pending_manager_usernames()
        if rows:
            listing = "\n".join(f"• {self.h(row['label'] or 'без имени')} <code>{row['tg_id']}</code>" for row in rows)
        else:
            listing = "Руководители пока не добавлены."
        pending_text = ""
        if pending:
            pending_rows = "\n".join(f"• @{self.h(row['username'])}" for row in pending)
            pending_text = f"\n\n<b>Ожидают первый вход:</b>\n{pending_rows}"
        body = (
            f"<b>Всего руководителей:</b> {len(rows)}\n\n"
            f"{listing}"
            f"{pending_text}"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "Добавить", "callback_data": "mgr:add"},
                    {"text": "Удалить", "callback_data": "mgr:remove_page:0"},
                ],
                [{"text": "Админ-панель", "callback_data": "admin:panel"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen("Руководители", body), keyboard, message_id)

    def send_settings_dashboard(self, chat_id: int, message_id: int = 0) -> None:
        body = (
            f"<b>Timezone:</b> {self.h(self.setting_timezone())}\n"
            f"<b>Сбор отчета:</b> {self.report_build_hour():02d}:{self.report_build_minute():02d}\n"
            f"<b>Отправка отчета:</b> {self.report_send_hour():02d}:{self.report_send_minute():02d}\n"
            f"<b>Разрыв сессии:</b> {self.work_gap_minutes()} мин\n"
            f"<b>Минимум входящего звонка:</b> {self.incoming_call_min_seconds()} сек"
        )
        keyboard = {
            "inline_keyboard": [
                [{"text": "Изменить timezone", "callback_data": "settings:timezone"}],
                [{"text": "Изменить время сбора", "callback_data": "settings:build_time"}],
                [{"text": "Изменить время отправки", "callback_data": "settings:send_time"}],
                [{"text": "Изменить разрыв сессии", "callback_data": "settings:gap"}],
                [{"text": "Изменить минимум входящего", "callback_data": "settings:incoming"}],
                [{"text": "Админ-панель", "callback_data": "admin:panel"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen("Настройки", body), keyboard, message_id)

    def ask_setting_value(self, chat_id: int, from_id: int, setting: str, message_id: int = 0) -> None:
        prompts = {
            "timezone": (
                "Timezone",
                'Введите timezone.\n\nПримеры:\nGMT+7\nUTC+7\nМСК+4\nAsia/Krasnoyarsk',
            ),
            "build_time": (
                "Время сбора отчета",
                'Введите время формирования отчета по указанному timezone в формате HH:MM.\n\nНапример: 01:00',
            ),
            "send_time": (
                "Время отправки отчета",
                'Введите время отправки отчета по указанному timezone в формате HH:MM.\n\nНапример: 09:00',
            ),
            "gap": (
                "Разрыв сессии",
                'Введите время, после которого перерыв считается разрывом непрерывной работы, в минутах.\n\nНапример: 10',
            ),
            "incoming": (
                "Минимум входящего звонка",
                'Введите минимальную длительность входящего звонка в секундах.\n\nНапример: 30',
            ),
        }
        title, prompt = prompts[setting]
        self.store.set_setting(f"awaiting_setting:{from_id}", setting)
        keyboard = {
            "inline_keyboard": [
                [{"text": "Отмена", "callback_data": "admin:settings"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        self.send_panel(chat_id, self.screen(title, self.h(prompt)), keyboard, message_id)

    def ask_manager_value(self, chat_id: int, from_id: int, message_id: int = 0) -> None:
        self.store.set_setting(f"awaiting_manager:{from_id}", "1")
        keyboard = {
            "inline_keyboard": [
                [{"text": "Отмена", "callback_data": "admin:managers"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }
        prompt = (
            "Введите Telegram ID или @username.\n\n"
            "Примеры:\n8608404966\n@manager_name\nmanager_name\n\n"
            "Если человек еще не писал боту, username будет сохранен и доступ включится после первого входа."
        )
        self.send_panel(chat_id, self.screen("Добавить руководителя", self.h(prompt)), keyboard, message_id)

    def handle_pending_setting_input(self, from_id: int, chat_id: int, text: str) -> bool:
        setting = self.store.get_setting(f"awaiting_setting:{from_id}")
        if not setting:
            return False
        if not self.is_admin(from_id):
            self.store.set_setting(f"awaiting_setting:{from_id}", "")
            self.send_message(chat_id, "Настройки может менять только разработчик.")
            return True
        try:
            self.apply_setting_value(setting, text.strip())
        except ValueError as exc:
            self.send_message(chat_id, f"Не получилось сохранить: {exc}\n\nПопробуйте еще раз или нажмите Настройки.")
            return True
        self.store.set_setting(f"awaiting_setting:{from_id}", "")
        self.send_message(chat_id, "Сохранено.", reply_markup={"inline_keyboard": [[{"text": "Настройки", "callback_data": "admin:settings"}]]})
        return True

    def handle_pending_manager_input(self, from_id: int, chat_id: int, text: str) -> bool:
        if self.store.get_setting(f"awaiting_manager:{from_id}") != "1":
            return False
        if not self.is_admin(from_id):
            self.store.set_setting(f"awaiting_manager:{from_id}", "")
            self.send_message(chat_id, "Руководителей может добавлять только разработчик.")
            return True
        try:
            notice = self.apply_manager_value(text.strip())
        except ValueError as exc:
            self.send_message(chat_id, f"Не получилось сохранить: {exc}\n\nПопробуйте еще раз или нажмите Руководители.")
            return True
        self.store.set_setting(f"awaiting_manager:{from_id}", "")
        self.send_message(chat_id, notice, reply_markup={"inline_keyboard": [[{"text": "Руководители", "callback_data": "admin:managers"}]]})
        return True

    def apply_setting_value(self, setting: str, value: str) -> None:
        if setting == "timezone":
            self.store.set_setting("timezone", self.parse_timezone(value))
            return
        if setting in ("build_time", "send_time"):
            hour, minute = self.parse_time(value)
            prefix = "report_build" if setting == "build_time" else "report_send"
            self.store.set_setting(f"{prefix}_hour", str(hour))
            self.store.set_setting(f"{prefix}_minute", str(minute))
            return
        if setting == "gap":
            minutes = self.parse_positive_int(value, "минуты", 1, 240)
            self.store.set_setting("work_session_gap_minutes", str(minutes))
            return
        if setting == "incoming":
            seconds = self.parse_positive_int(value, "секунды", 0, 3600)
            self.store.set_setting("incoming_call_min_duration_seconds", str(seconds))
            return
        raise ValueError("неизвестная настройка")

    @staticmethod
    def parse_time(value: str) -> tuple[int, int]:
        parts = value.strip().split(":")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise ValueError("введите время в формате HH:MM, например 01:00")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("час должен быть 0-23, минуты 0-59")
        return hour, minute

    @staticmethod
    def parse_positive_int(value: str, label: str, minimum: int, maximum: int) -> int:
        if not value.strip().isdigit():
            raise ValueError(f"введите целое число: {label}")
        number = int(value.strip())
        if not (minimum <= number <= maximum):
            raise ValueError(f"значение должно быть от {minimum} до {maximum}")
        return number

    @staticmethod
    def parse_timezone(value: str) -> str:
        raw = value.strip()
        normalized = raw.upper().replace(" ", "")
        if normalized.startswith("GMT") or normalized.startswith("UTC"):
            offset_text = normalized[3:]
            return fixed_offset_timezone(offset_text)
        if normalized.startswith("МСК") or normalized.startswith("MSK"):
            offset_text = normalized[3:]
            offset = int(offset_text) if offset_text else 0
            return fixed_offset_timezone(str(3 + offset))
        try:
            ZoneInfo(raw)
            return raw
        except Exception as exc:
            raise ValueError('timezone должен быть вроде GMT+7, МСК+4 или Asia/Krasnoyarsk') from exc

    @staticmethod
    def back_home_markup() -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "Главное меню", "callback_data": "main"}]]}

    def employee_report_list_markup(self, buttons: list[dict[str, str]], report_date: dt.date, department_key: str = "all", page: int = 0) -> dict[str, Any]:
        page_count = max(1, (len(buttons) + REPORT_PAGE_SIZE - 1) // REPORT_PAGE_SIZE)
        page = max(0, min(page, page_count - 1))
        start = page * REPORT_PAGE_SIZE
        rows = [[button] for button in buttons[start : start + REPORT_PAGE_SIZE]]
        nav = []
        if page > 0:
            nav.append({"text": "←", "callback_data": f"report:dept:{report_date.isoformat()}:{department_key}:{page - 1}"})
        nav.append({"text": f"{page + 1}/{page_count}", "callback_data": f"report:dept:{report_date.isoformat()}:{department_key}:{page}"})
        if page + 1 < page_count:
            nav.append({"text": "→", "callback_data": f"report:dept:{report_date.isoformat()}:{department_key}:{page + 1}"})
        rows.append(nav)
        rows.append([{"text": "К отделам", "callback_data": f"report:list:{report_date.isoformat()}"}])
        return {"inline_keyboard": rows}

    def employee_report_nav_markup(self, from_id: int, report_date: dt.date, amo_user_id: int, department_key: str, page: int = 0) -> dict[str, Any]:
        rows: list[list[dict[str, str]]] = []
        previous_day = self.previous_allowed_workday(from_id, report_date)
        next_day = self.next_allowed_workday(from_id, report_date)
        default_date = self.default_report_date(from_id)
        nav = [
            {
                "text": "←",
                "callback_data": f"report:emp:{previous_day.isoformat()}:{amo_user_id}:{department_key}:0" if previous_day else f"report:emp:{report_date.isoformat()}:{amo_user_id}:{department_key}:{page}",
            },
            {"text": report_date.strftime("%d.%m"), "callback_data": f"report:dept:{report_date.isoformat()}:{department_key}:{page}"},
            {
                "text": "→",
                "callback_data": f"report:emp:{next_day.isoformat()}:{amo_user_id}:{department_key}:0" if next_day else f"report:emp:{report_date.isoformat()}:{amo_user_id}:{department_key}:{page}",
            },
        ]
        rows.append(nav)
        rows.append([{"text": "К списку сотрудников", "callback_data": f"report:dept:{default_date.isoformat()}:{department_key}:0"}])
        return {"inline_keyboard": rows}

    @staticmethod
    def back_reports_markup() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "Назад к отчетам", "callback_data": "reports:main"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        }

    def help_text(self) -> str:
        return (
            "CRM control-agent\n\n"
            "/today - отчет за сегодня\n"
            "/yesterday - отчет за вчера\n"
            "/date YYYY-MM-DD - отчет за дату\n"
            "/employees - отслеживаемые сотрудники\n"
            "/timezone - часовой пояс аккаунта\n"
            "/admin - админ-панель разработчика"
        )

    def employees_text(self) -> str:
        rows = self.store.employees(active_only=True)
        if not rows:
            return "Сотрудники для отслеживания пока не выбраны."
        return "Отслеживаемые сотрудники:\n" + "\n".join(
            f"{row['amo_user_id']} - {row['display_name'] or 'без имени'}" for row in rows
        )

    def managers_text(self) -> str:
        rows = self.store.managers()
        if not rows:
            return "Руководители пока не добавлены."
        return "Руководители:\n" + "\n".join(f"{row['tg_id']} - {row['label'] or 'без имени'}" for row in rows)

    def apply_manager_value(self, value: str) -> str:
        raw = value.strip()
        if not raw:
            raise ValueError("введите Telegram ID или @username")
        if raw.lstrip("-").isdigit():
            tg_id = int(raw)
            self.store.add_manager(tg_id, "")
            return f"Руководитель добавлен: {tg_id}"
        username = raw.lstrip("@").strip().lower()
        if not username or any(ch.isspace() for ch in username):
            raise ValueError("username должен быть без пробелов")
        self.store.add_pending_manager_username(username, f"@{username}")
        return f"Руководитель будет активирован после первого входа: @{username}"

    def activate_pending_manager(self, tg_id: int, username: str) -> None:
        if not username or self.store.is_manager(tg_id):
            return
        pending = self.store.pending_manager_username(username)
        if not pending:
            return
        self.store.add_manager(tg_id, pending.get("label") or f"@{username.lstrip('@')}")
        self.store.remove_pending_manager_username(username)
        logger.info("Pending manager activated: tg_id={} username={}", tg_id, username)

    def add_manager(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.send_message(chat_id, "Формат: /add_manager TG_ID Имя")
            return
        tg_id = int(args[0])
        label = " ".join(args[1:]).strip()
        self.store.add_manager(tg_id, label)
        self.send_message(chat_id, f"Руководитель добавлен: {tg_id} {label}".strip())

    def remove_manager(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.send_message(chat_id, "Формат: /remove_manager TG_ID")
            return
        self.store.remove_manager(int(args[0]))
        self.send_message(chat_id, "Руководитель удален.")

    def send_remove_manager_menu(self, chat_id: int, message_id: int = 0, page: int = 0) -> None:
        rows = self.store.managers()
        buttons = [
            {"text": f"Удалить {row['label'] or row['tg_id']} {row['tg_id']}", "callback_data": f"mgr:remove:{row['tg_id']}"}
            for row in rows
        ]
        markup = self.paged_keyboard(buttons, page, "mgr:remove_page")
        if markup is None:
            markup = {"inline_keyboard": []}
        markup["inline_keyboard"].extend(
            [
                [{"text": "Назад к руководителям", "callback_data": "admin:managers"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        )
        text = "Выберите руководителя для удаления." if rows else "Руководителей для удаления пока нет."
        self.send_panel(chat_id, self.screen("Удаление руководителей", self.h(text)), markup, message_id, parse_mode="HTML")

    def remove_manager_from_button(self, chat_id: int, tg_id: int, message_id: int = 0) -> None:
        self.store.remove_manager(tg_id)
        self.send_managers_dashboard(chat_id, message_id)

    def add_employee_command(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.send_employee_sync_menu(chat_id, page=0)
            return
        amo_user_id = int(args[0])
        label = " ".join(args[1:]).strip()
        if not label:
            for user in self.candidate_amo_users()[0]:
                if int(user["id"]) == amo_user_id:
                    label = user.get("name") or ""
                    break
        self.store.add_employee(amo_user_id, label)
        self.send_message(chat_id, f"Сотрудник добавлен: {amo_user_id} {label}".strip())

    def remove_employee_command(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.send_remove_employee_menu(chat_id, page=0)
            return
        self.store.remove_employee(int(args[0]))
        self.send_message(chat_id, "Сотрудник выключен из отслеживания.")

    def employee_allowlist(self) -> set[str]:
        path = self.config.employee_allowlist_path
        if not path.exists():
            return set()
        emails: set[str] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            value = line.strip().lower()
            if value and not value.startswith("#"):
                emails.add(value)
        return emails

    def candidate_amo_users(self) -> tuple[list[dict[str, Any]], int, set[str]]:
        amo_users = sorted(self.amo.users(), key=lambda user: ((user.get("name") or "").lower(), int(user["id"])))
        allowlist = self.employee_allowlist()
        if not allowlist:
            return amo_users, len(amo_users), allowlist
        filtered = [user for user in amo_users if (user.get("email") or "").strip().lower() in allowlist]
        return filtered, len(amo_users), allowlist

    def employee_sync_state(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        amo_users, _, _ = self.candidate_amo_users()
        amo_ids = {int(user["id"]) for user in amo_users}
        rows = self.store.employees(active_only=False)
        active_rows = [row for row in rows if int(row["is_active"]) == 1]
        active_ids = {int(row["amo_user_id"]) for row in active_rows}
        addable = [user for user in amo_users if int(user["id"]) not in active_ids]
        vanished = [row for row in active_rows if int(row["amo_user_id"]) not in amo_ids]
        return addable, active_rows, vanished

    def send_employee_sync_menu(self, chat_id: int, page: int = 0, message_id: int = 0, notice: str = "") -> None:
        addable, active_rows, vanished = self.employee_sync_state()
        _, total_amo_users, allowlist = self.candidate_amo_users()
        buttons = [
            {"text": f"Добавить {self.amo_user_label(user)}", "callback_data": f"emp:add:{int(user['id'])}"}
            for user in addable
        ]
        for row in vanished:
            label = row["display_name"] or "без имени"
            buttons.append(
                {
                    "text": f"Отключить отсутствующего {label} {row['amo_user_id']}",
                    "callback_data": f"emp:disable:{row['amo_user_id']}",
                }
            )

        source = (
            f"allowlist {len(allowlist)} email из data/employee_allowlist.txt"
            if allowlist
            else f"все amoCRM users {total_amo_users}"
        )
        if buttons:
            text = (
                "Сверка сотрудников с amoCRM\n\n"
                + (f"{notice}\n\n" if notice else "")
                + f"Активно в боте: {len(active_rows)}\n"
                + f"Можно добавить из amoCRM: {len(addable)}\n"
                + f"Есть в боте, но не найдены в amoCRM: {len(vanished)}\n\n"
                + f"Источник: {source}\n\n"
                + "Нажмите кнопку нужного сотрудника."
            )
        else:
            text = (
                "Сверка сотрудников с amoCRM\n\n"
                + (f"{notice}\n\n" if notice else "")
                + f"Активно в боте: {len(active_rows)}\n"
                + f"Источник: {source}\n"
                + "Все текущие пользователи amoCRM уже добавлены, отсутствующих активных сотрудников нет."
            )
        markup = self.paged_keyboard(buttons, page, "emp:sync") or {"inline_keyboard": []}
        markup["inline_keyboard"].extend(
            [
                [{"text": "Назад к сотрудникам", "callback_data": "admin:employees"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        )
        self.send_panel(chat_id, self.screen("Сверка сотрудников", self.h(text)), markup, message_id, parse_mode="HTML")

    def send_remove_employee_menu(self, chat_id: int, page: int = 0, message_id: int = 0) -> None:
        rows = self.store.employees(active_only=True)
        buttons = [
            {
                "text": f"Удалить {row['display_name'] or 'без имени'} {row['amo_user_id']}",
                "callback_data": f"emp:disable:{row['amo_user_id']}",
            }
            for row in rows
        ]
        text = "Выключить сотрудника из отслеживания" if buttons else "Активных сотрудников в боте пока нет."
        markup = self.paged_keyboard(buttons, page, "emp:remove_page") or {"inline_keyboard": []}
        markup["inline_keyboard"].extend(
            [
                [{"text": "Назад к сотрудникам", "callback_data": "admin:employees"}],
                [{"text": "Главное меню", "callback_data": "main"}],
            ]
        )
        self.send_panel(chat_id, self.screen("Удаление сотрудников", self.h(text)), markup, message_id, parse_mode="HTML")

    def add_employee_from_button(self, amo_user_id: int) -> str:
        for user in self.candidate_amo_users()[0]:
            if int(user["id"]) == amo_user_id:
                label = user.get("name") or ""
                self.store.add_employee(amo_user_id, label)
                return f"Добавлен сотрудник: {label} {amo_user_id}"
        return f"Сотрудник {amo_user_id} не найден в разрешенном списке amoCRM."

    @staticmethod
    def amo_user_label(user: dict[str, Any]) -> str:
        return f"{user.get('name') or 'без имени'} {user.get('id')}"

    @staticmethod
    def paged_keyboard(buttons: list[dict[str, str]], page: int, page_prefix: str) -> dict[str, Any] | None:
        if not buttons:
            return None
        page_count = max(1, (len(buttons) + EMPLOYEE_PAGE_SIZE - 1) // EMPLOYEE_PAGE_SIZE)
        page = max(0, min(page, page_count - 1))
        start = page * EMPLOYEE_PAGE_SIZE
        rows = [[button] for button in buttons[start : start + EMPLOYEE_PAGE_SIZE]]
        nav = []
        if page > 0:
            nav.append({"text": "Назад", "callback_data": f"{page_prefix}:{page - 1}"})
        if page + 1 < page_count:
            nav.append({"text": "Дальше", "callback_data": f"{page_prefix}:{page + 1}"})
        if nav:
            rows.append(nav)
        return {"inline_keyboard": rows}

    def timezone_text(self) -> str:
        settings = self.amo.account_datetime_settings()
        return (
            "Timezone amoCRM:\n"
            f"{settings.get('timezone', 'UTC')} ({settings.get('timezone_offset', 'offset неизвестен')})\n\n"
            "В API пользователей timezone-поля нет; для расписания используется timezone аккаунта."
        )

    def send_report_for_date(self, chat_id: int, report_date: dt.date) -> None:
        try:
            self.send_message(chat_id, self.build_and_save_report(report_date))
        except AmoCRMError as exc:
            logger.exception("report failed")
            self.send_message(chat_id, f"amoCRM вернула ошибку: {exc}")

    def build_and_save_report(self, report_date: dt.date) -> str:
        text, raw = build_daily_report(self.amo, self.store, self.config, report_date)
        self.store.save_report(report_date.isoformat(), raw["timezone"], text, raw)
        return text

    def send_saved_report_to_managers(self, report_date: dt.date, force: bool = False) -> int:
        report = self.store.report(report_date.isoformat())
        if report is None:
            self.build_and_save_report(report_date)
            report = self.store.report(report_date.isoformat())
        assert report is not None

        sent = 0
        for manager in self.store.managers():
            tg_id = int(manager["tg_id"])
            if not force and self.store.was_sent(report_date.isoformat(), tg_id):
                continue
            raw = self.store.report_raw(report_date.isoformat()) or {}
            groups = self.report_department_groups(raw.get("employees", []))
            rows = [
                [{"text": f"{DEPARTMENT_LABELS[key]} ({len(groups.get(key, []))})", "callback_data": f"report:dept:{report_date.isoformat()}:{key}:0"}]
                for key in DEPARTMENT_ORDER
                if groups.get(key)
            ]
            rows.append([{"text": "Главное меню", "callback_data": "main"}])
            body = (
                f"<b>Отчет готов</b>\n"
                f"Дата: {report_date.strftime('%d.%m.%Y')}\n"
                f"Сформировано: {self.h(self.fmt_dt(report['built_at']))}\n\n"
                "Выберите отдел."
            )
            self.send_message(tg_id, body, reply_markup={"inline_keyboard": rows}, parse_mode="HTML")
            self.store.mark_sent(report_date.isoformat(), tg_id)
            sent += 1
        return sent

    def scheduler_tick(self) -> None:
        now = self.current_account_datetime()
        report_date = self.previous_workday(now.date())
        built_key = f"built:{report_date.isoformat()}"
        sent_key = f"sent:{report_date.isoformat()}"

        if now.hour == self.report_build_hour() and now.minute >= self.report_build_minute():
            if self.store.get_setting(built_key) != "1":
                self.build_and_save_report(report_date)
                self.store.set_setting(built_key, "1")
                logger.info("built daily report for {}", report_date)

        if now.hour == self.report_send_hour() and now.minute >= self.report_send_minute():
            if self.store.get_setting(sent_key) != "1":
                self.send_saved_report_to_managers(report_date)
                self.store.set_setting(sent_key, "1")
                logger.info("sent daily report for {}", report_date)

    def current_account_datetime(self) -> dt.datetime:
        return dt.datetime.now(ZoneInfo(self.setting_timezone()))

    def current_account_date(self) -> dt.date:
        return self.current_account_datetime().date()


def main() -> None:
    config = load_config()
    store = Store(config.database_path)
    amo = ReadOnlyAmoCRMClient(config.amocrm_base_url, config.amocrm_access_token, config.amocrm_rps_limit)
    bot = TelegramBot(config, store, amo)
    try:
        bot.run()
    finally:
        store.close()
