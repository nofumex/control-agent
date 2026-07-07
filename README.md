# control-agent

Telegram-agent for read-only CRM activity control in amoCRM.

## Run

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

`main.py` automatically adds `src` to `PYTHONPATH`, so the bot can be started from the project root without extra shell setup.

If startup says that Telegram polling is already busy, the same bot token is already running somewhere else.
Stop the other bot instance first, then run `python main.py` again.
`TG_BOT_TOKEN` must be unique for this agent if another Sinai bot is already running with polling.

## What It Counts

- continuous work time per day: gaps between events are counted only when the gap is 10 minutes or less;
- completed tasks;
- task deadline changes;
- overdue incomplete tasks at the end of the report day;
- activity events: completed task, common note, outgoing call, incoming call longer than 30 seconds;
- bonus program notification field changes: daily count of changes to `Уведомлен о бонусной программе?` per manager.

The bot uses only read-only amoCRM `GET` requests. It does not write anything to CRM.
Telegram is implemented like the sibling Sinai agents: direct `requests` calls to Telegram Bot API (`getUpdates`, `sendMessage`, `answerCallbackQuery`) without `python-telegram-bot`, `httpx`, or APScheduler.
amoCRM requests are throttled to no more than 7 requests per second.

Logs use `loguru`. Console logs are written in a compact structured format, and the same stream is saved to:

`logs/control-agent.log`

Useful env knobs:

- `LOG_LEVEL=INFO`
- `FILE_LOG_LEVEL=INFO`
- `BONUS_PROGRAM_FIELD_ID=603464` for the amoCRM field `Уведомлен о бонусной программе?`; set `0` to disable this counter.

At `INFO` level the terminal shows CRM sync progress: report date, loaded events, current employee, overdue task fetches, call-note duration lookups, page counts, and sync completion time.

## Timezone

Report scheduling uses the account timezone from:

`GET /api/v4/account?with=datetime_settings`

In amoCRM users API, individual users do not expose a timezone field, so reports are scheduled by the account timezone.

## Telegram Commands

- `/start`, `/help` - opens the main dashboard with inline buttons.
- `/admin` - developer admin panel, only for `ADMIN_ID`.
- `/employees` - active tracked employees.
- `/sync_employees` - compare local employees with amoCRM and show add/remove buttons.
- `/add_employee` - same interactive add screen.
- `/add_employee AMO_USER_ID [name]` - manual add.
- `/remove_employee` - interactive remove screen.
- `/remove_employee AMO_USER_ID` - manual remove.
- `/today`, `/yesterday`, `/date YYYY-MM-DD` - reports.
- `/timezone` - amoCRM account timezone.

Admin commands:

- `/add_manager TG_ID [name]`
- `/remove_manager TG_ID`
- `/managers`
- `/build_report YYYY-MM-DD`
- `/send_report YYYY-MM-DD`

`ADMIN_ID` is the developer ID for `/admin`. Managers are added separately and can view employee statistics.

The normal flow is button-first:

- main dashboard -> reports -> employee button -> employee report card;
- admins see today's live reports plus the previous 5 working days;
- managers see already formed reports for past working days, not today's live data;
- employee report cards have date navigation buttons where the user is allowed to view that date.

`/today text` searches employees by name, partial name, email, transliterated email surname, or amoCRM ID. Examples:

- `/today павел`
- `/today карепов`
- `/today karepov`
- `/today 2328073`

On startup the bot builds report snapshots for today and the previous 5 working days. Then it refreshes live snapshots every 5 minutes.

Admin settings are editable from the Telegram UI. Press a setting button, then send the value as text:

- timezone: `GMT+7`, `UTC+7`, `МСК+4`, or `Asia/Krasnoyarsk`;
- report build time: `01:00`;
- report send time: `09:00`;
- continuous-session gap in minutes: `10`;
- minimum incoming-call duration in seconds: `30`.

Changed values are stored in SQLite and used by the next report builds.

## Employee List Source

The bot does not use every technical user returned by `GET /api/v4/users` as an employee.
Tracked employee candidates are limited by email allowlist:

`data/employee_allowlist.txt`

If an email from this file appears in amoCRM and is not active locally, `/sync_employees` shows a button:

`Добавить Имя ID`

If an active local employee is no longer in the allowlisted amoCRM users, `/sync_employees` offers to disable that employee.
