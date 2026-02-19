"""
Telegram Reminder Bot for Unitex Synthetics
=============================================
A personal reminder chatbot that supports:
- Natural language reminder creation
- Recurring reminders (daily, weekly, monthly)
- Client follow-up tracking
- Snooze & complete actions
- Timezone-aware scheduling (IST)

Setup:
1. Create a bot via @BotFather on Telegram -> get your BOT_TOKEN
2. Set your TELEGRAM_USER_ID (so only you can use the bot)
3. pip install python-telegram-bot apscheduler pytz
4. python bot.py
"""

import os
import json
import logging
import re
import asyncio
import calendar
import functools
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# Self-improvement engine (optional -- works without ANTHROPIC_API_KEY)
try:
    from self_improve import (
        generate_patch, generate_plugin, apply_patch, apply_plugin,
        load_plugins, create_backup, rollback, list_backups,
        get_bot_stats, get_improvement_history, restart_bot,
        validate_bot_patch, validate_plugin, ANTHROPIC_API_KEY,
        BOT_FILE,
    )
    SELF_IMPROVE_AVAILABLE = True
except ImportError:
    SELF_IMPROVE_AVAILABLE = False

# --- Configuration -----------------------------------------------------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

# Your Telegram user ID -- restricts bot to only you
# Find yours by messaging @userinfobot on Telegram
AUTHORIZED_USER_ID = int(os.environ.get("TELEGRAM_USER_ID", "0"))

TIMEZONE = ZoneInfo("Asia/Kolkata")
DB_FILE = Path("reminders.json")

# --- Logging -----------------------------------------------------------------

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# --- Database (JSON file-based -- simple, portable, no dependencies) ---------

_db_lock = asyncio.Lock()


def _load_db_sync() -> dict:
    """Load reminders from JSON file. Handles corruption gracefully."""
    if DB_FILE.exists():
        try:
            with open(DB_FILE, "r") as f:
                data = json.load(f)
            # Validate structure
            if "reminders" in data and "next_id" in data:
                return data
            logger.warning("DB file has invalid structure, resetting.")
        except (json.JSONDecodeError, ValueError) as e:
            logger.error(f"DB file corrupted: {e}")
            # Backup the corrupted file before resetting
            backup = DB_FILE.with_suffix(
                f".backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            )
            DB_FILE.rename(backup)
            logger.info(f"Corrupted DB backed up to {backup}")
    return {"reminders": [], "next_id": 1}


def _save_db_sync(db: dict):
    """Persist reminders to JSON file with atomic write."""
    tmp_file = DB_FILE.with_suffix(".tmp")
    with open(tmp_file, "w") as f:
        json.dump(db, f, indent=2, default=str)
    tmp_file.replace(DB_FILE)  # Atomic rename -- prevents partial writes


async def load_db() -> dict:
    """Async wrapper: load DB without blocking the event loop."""
    return await asyncio.to_thread(_load_db_sync)


async def save_db(db: dict):
    """Async wrapper: save DB without blocking the event loop."""
    await asyncio.to_thread(_save_db_sync, db)


# --- Authorization Middleware ------------------------------------------------

def authorized(func):
    """Decorator to restrict bot access to authorized user only.

    SECURITY: Fails closed -- if AUTHORIZED_USER_ID is not configured (0),
    all access is denied rather than allowing everyone in.
    """
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if AUTHORIZED_USER_ID == 0 or update.effective_user.id != AUTHORIZED_USER_ID:
            if update.message:
                await update.message.reply_text("Unauthorized. This bot is private.")
            elif update.callback_query:
                await update.callback_query.answer("Unauthorized.", show_alert=True)
            return
        return await func(update, context)
    return wrapper


# --- Time Parsing ------------------------------------------------------------

def parse_time_expression(text: str) -> tuple[datetime | None, str | None]:
    """
    Parse natural language time expressions.
    Returns (datetime, remaining_text) or (None, None) if unparseable.

    Supports:
    - "in 30 min", "in 2 hours", "in 3 days"
    - "tomorrow 10am", "tomorrow 3:30pm"
    - "today 5pm", "today 17:00"
    - "March 5 10am", "5 Mar 2pm"
    - "Monday 9am", "next Friday 2pm"
    - Bare times: "10am", "3:30pm", "17:00" (assumes today/tomorrow)
    """
    now = datetime.now(TIMEZONE)
    text_lower = text.lower().strip()

    # Pattern: "in X minutes/hours/days"
    match = re.match(
        r"in\s+(\d+)\s*(min(?:ute)?s?|hrs?|hours?|days?|weeks?)\s*(.*)",
        text_lower,
    )
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        remainder = match.group(3).strip()
        if unit.startswith("min"):
            dt = now + timedelta(minutes=amount)
        elif unit.startswith("h"):
            dt = now + timedelta(hours=amount)
        elif unit.startswith("d"):
            dt = now + timedelta(days=amount)
        elif unit.startswith("w"):
            dt = now + timedelta(weeks=amount)
        else:
            return None, None
        return dt, remainder if remainder else None

    # Helper: parse time string like "10am", "3:30pm", "17:00"
    def parse_time_of_day(t: str) -> tuple[int, int] | None:
        t = t.strip().lower()
        # 24-hour format
        m = re.match(r"(\d{1,2}):(\d{2})$", t)
        if m:
            hour, minute = int(m.group(1)), int(m.group(2))
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour, minute
            return None
        # 12-hour format
        m = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", t)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2)) if m.group(2) else 0
            if hour < 1 or hour > 12 or minute < 0 or minute > 59:
                return None
            if m.group(3) == "pm" and hour != 12:
                hour += 12
            elif m.group(3) == "am" and hour == 12:
                hour = 0
            return hour, minute
        return None

    # Pattern: "today/tomorrow [time]"
    match = re.match(r"(today|tomorrow)\s+(.+)", text_lower)
    if match:
        day_word = match.group(1)
        time_part = match.group(2).strip()

        # Try to separate time from the reminder text
        time_tokens = time_part.split()
        parsed_time = parse_time_of_day(time_tokens[0])

        if parsed_time:
            hour, minute = parsed_time
            base = now if day_word == "today" else now + timedelta(days=1)
            dt = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            # If "today" and time already passed, advance to tomorrow
            if day_word == "today" and dt <= now:
                dt += timedelta(days=1)
            remainder = " ".join(time_tokens[1:]).strip()
            return dt, remainder if remainder else None

    # Pattern: day of week -- "monday 9am", "next friday 2pm"
    days_of_week = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
        "mon": 0, "tue": 1, "wed": 2, "thu": 3,
        "fri": 4, "sat": 5, "sun": 6,
    }
    match = re.match(
        r"(?:next\s+)?(" + "|".join(days_of_week.keys()) + r")\s+(.+)",
        text_lower,
    )
    if match:
        target_day = days_of_week[match.group(1)]
        time_and_rest = match.group(2).strip()
        time_tokens = time_and_rest.split()
        parsed_time = parse_time_of_day(time_tokens[0])

        if parsed_time:
            hour, minute = parsed_time
            days_ahead = target_day - now.weekday()
            if days_ahead <= 0:
                days_ahead += 7
            dt = (now + timedelta(days=days_ahead)).replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            remainder = " ".join(time_tokens[1:]).strip()
            return dt, remainder if remainder else None

    # Pattern: date -- "March 5 10am", "5 Mar 2pm"
    months = {
        "jan": 1, "january": 1, "feb": 2, "february": 2,
        "mar": 3, "march": 3, "apr": 4, "april": 4,
        "may": 5, "jun": 6, "june": 6,
        "jul": 7, "july": 7, "aug": 8, "august": 8,
        "sep": 9, "september": 9, "oct": 10, "october": 10,
        "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    month_pattern = "|".join(months.keys())

    # "March 5 10am [text]" or "5 March 10am [text]"
    match = re.match(
        rf"(?:(\d{{1,2}})\s+({month_pattern})|({month_pattern})\s+(\d{{1,2}}))\s+(.+)",
        text_lower,
    )
    if match:
        if match.group(1):
            day = int(match.group(1))
            month = months[match.group(2)]
        else:
            month = months[match.group(3)]
            day = int(match.group(4))

        rest = match.group(5).strip()
        time_tokens = rest.split()
        parsed_time = parse_time_of_day(time_tokens[0])

        if parsed_time:
            hour, minute = parsed_time
            year = now.year
            try:
                dt = datetime(year, month, day, hour, minute, tzinfo=TIMEZONE)
            except ValueError:
                return None, None  # Invalid date (e.g., Feb 30)
            if dt < now:
                dt = dt.replace(year=year + 1)
            remainder = " ".join(time_tokens[1:]).strip()
            return dt, remainder if remainder else None

    # Pattern: bare time -- "10am", "3:30pm" (assumes today if future, else tomorrow)
    time_tokens = text_lower.split()
    if not time_tokens:
        return None, None
    parsed_time = parse_time_of_day(time_tokens[0])
    if parsed_time and len(time_tokens) >= 1:
        hour, minute = parsed_time
        dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        remainder = " ".join(time_tokens[1:]).strip()
        return dt, remainder if remainder else None

    return None, None


# --- Markdown Escaping -------------------------------------------------------

def _escape_markdown(text: str) -> str:
    """Escape Telegram Markdown v1 special characters in user input."""
    for char in ('_', '*', '`', '[', ']'):
        text = text.replace(char, f'\\{char}')
    return text


# --- Reminder Scheduling ----------------------------------------------------

scheduler = AsyncIOScheduler(timezone=TIMEZONE)


async def send_reminder(
    bot, chat_id: int, reminder_id: int, text: str, recurrence: str | None = None,
):
    """Send reminder notification with action buttons."""
    keyboard = [
        [
            InlineKeyboardButton("Done", callback_data=f"done_{reminder_id}"),
            InlineKeyboardButton("15 min", callback_data=f"snooze_{reminder_id}_15"),
            InlineKeyboardButton("1 hr", callback_data=f"snooze_{reminder_id}_60"),
        ],
        [
            InlineKeyboardButton("3 hrs", callback_data=f"snooze_{reminder_id}_180"),
            InlineKeyboardButton("Tomorrow", callback_data=f"snooze_{reminder_id}_1440"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    safe_text = _escape_markdown(text)
    recurrence_label = f"\nRecurs: {recurrence}" if recurrence else ""

    try:
        await bot.send_message(
            chat_id=chat_id,
            text=f"*Reminder #{reminder_id}*\n\n{safe_text}{recurrence_label}",
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )
    except Exception as e:
        logger.error(f"Failed to send reminder #{reminder_id}: {e}")
        return

    # If recurring, schedule the next occurrence
    if recurrence:
        async with _db_lock:
            db = await load_db()
            for r in db["reminders"]:
                if r["id"] == reminder_id:
                    next_time = compute_next_recurrence(
                        datetime.fromisoformat(r["time"]), recurrence
                    )
                    r["time"] = next_time.isoformat()
                    await save_db(db)
                    schedule_reminder(bot, chat_id, r)
                    break


def compute_next_recurrence(current_time: datetime, recurrence: str) -> datetime:
    """Compute next occurrence based on recurrence type."""
    if recurrence == "daily":
        return current_time + timedelta(days=1)
    elif recurrence == "weekly":
        return current_time + timedelta(weeks=1)
    elif recurrence == "monthly":
        month = current_time.month + 1
        year = current_time.year
        if month > 12:
            month = 1
            year += 1
        # Clamp day to max valid day for target month (e.g., 31 -> 28 for Feb)
        max_day = calendar.monthrange(year, month)[1]
        day = min(current_time.day, max_day)
        return current_time.replace(year=year, month=month, day=day)
    elif recurrence == "weekdays":
        next_day = current_time + timedelta(days=1)
        while next_day.weekday() >= 5:  # Skip Saturday (5) and Sunday (6)
            next_day += timedelta(days=1)
        return next_day
    return current_time + timedelta(days=1)


def schedule_reminder(bot, chat_id: int, reminder: dict):
    """Schedule a reminder with APScheduler."""
    job_id = f"reminder_{reminder['id']}"

    # Remove existing job if any
    existing = scheduler.get_job(job_id)
    if existing:
        existing.remove()

    trigger_time = datetime.fromisoformat(reminder["time"])
    if trigger_time.tzinfo is None:
        trigger_time = trigger_time.replace(tzinfo=TIMEZONE)

    # Only schedule if in the future
    if trigger_time > datetime.now(TIMEZONE):
        scheduler.add_job(
            send_reminder,
            "date",
            run_date=trigger_time,
            args=[bot, chat_id, reminder["id"], reminder["text"],
                  reminder.get("recurrence")],
            id=job_id,
            replace_existing=True,
        )
        logger.info(f"Scheduled reminder #{reminder['id']} for {trigger_time}")


# --- Command Handlers --------------------------------------------------------

@authorized
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Welcome message and usage guide."""
    await update.message.reply_text(
        "*Unitex Reminder Bot*\n\n"
        "I'll help you stay on top of follow-ups, deadlines, and tasks.\n\n"
        "*Create Reminders:*\n"
        "Just type naturally:\n"
        "- `remind me in 30 min to call the supplier`\n"
        "- `tomorrow 10am send pricing to Al-Futtaim`\n"
        "- `Friday 3pm review sample shipment status`\n"
        "- `March 10 9am EU trade fair preparation`\n\n"
        "*Recurring Reminders:*\n"
        "`/every daily 9am check production status`\n"
        "`/every weekdays 10am review inbox`\n"
        "`/every weekly monday 9am team sync`\n"
        "`/every monthly 1 10am send monthly report`\n\n"
        "*Manage:*\n"
        "`/list` -- View all active reminders\n"
        "`/done <id>` -- Mark complete\n"
        "`/delete <id>` -- Delete a reminder\n"
        "`/clear` -- Clear all completed\n"
        "`/today` -- Today's reminders\n\n"
        "*Client Follow-ups:*\n"
        "`/followup <client> <days> <note>`\n"
        "Example: `/followup Gerhard 3 Send revised samples`\n\n"
        f"Your User ID: `{update.effective_user.id}`",
        parse_mode="Markdown",
    )


@authorized
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all active reminders."""
    async with _db_lock:
        db = await load_db()

    active = [r for r in db["reminders"] if r.get("status") != "done"]
    if not active:
        await update.message.reply_text("No active reminders. You're all clear!")
        return

    active.sort(key=lambda r: r["time"])
    lines = ["*Active Reminders:*\n"]
    for r in active:
        dt = datetime.fromisoformat(r["time"])
        time_str = dt.strftime("%b %d, %I:%M %p")
        recur = f" (recurs: {r['recurrence']})" if r.get("recurrence") else ""
        tag = f" [{r['tag']}]" if r.get("tag") else ""
        lines.append(
            f"  `#{r['id']}` -- {time_str}{recur}{tag}\n"
            f"  _{_escape_markdown(r['text'])}_\n"
        )

    # Telegram has a 4096 char message limit -- send in chunks
    message = ""
    for line in lines:
        if len(message) + len(line) > 3900:  # Leave margin
            await update.message.reply_text(message, parse_mode="Markdown")
            message = ""
        message += line + "\n"
    if message.strip():
        await update.message.reply_text(message, parse_mode="Markdown")


@authorized
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show today's reminders."""
    async with _db_lock:
        db = await load_db()

    now = datetime.now(TIMEZONE)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    todays = [
        r for r in db["reminders"]
        if r.get("status") != "done"
        and today_start
            <= datetime.fromisoformat(r["time"]).replace(tzinfo=TIMEZONE)
            < today_end
    ]

    if not todays:
        await update.message.reply_text("No reminders for today.")
        return

    todays.sort(key=lambda r: r["time"])
    lines = ["*Today's Reminders:*\n"]
    for r in todays:
        dt = datetime.fromisoformat(r["time"])
        time_str = dt.strftime("%I:%M %p")
        status = "DONE" if r.get("status") == "done" else "PENDING"
        lines.append(
            f"  [{status}] `#{r['id']}` {time_str}"
            f" -- _{_escape_markdown(r['text'])}_"
        )

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@authorized
async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mark a reminder as complete."""
    if not context.args:
        await update.message.reply_text("Usage: `/done <id>`", parse_mode="Markdown")
        return

    try:
        reminder_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Invalid ID. Use a number.")
        return

    async with _db_lock:
        db = await load_db()
        for r in db["reminders"]:
            if r["id"] == reminder_id:
                r["status"] = "done"
                r["completed_at"] = datetime.now(TIMEZONE).isoformat()
                await save_db(db)
                # Cancel scheduled job
                job = scheduler.get_job(f"reminder_{reminder_id}")
                if job:
                    job.remove()
                await update.message.reply_text(
                    f"Reminder #{reminder_id} marked as done!"
                )
                return

    await update.message.reply_text(f"Reminder #{reminder_id} not found.")


@authorized
async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Delete a reminder permanently."""
    if not context.args:
        await update.message.reply_text(
            "Usage: `/delete <id>`", parse_mode="Markdown"
        )
        return

    try:
        reminder_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Invalid ID.")
        return

    async with _db_lock:
        db = await load_db()
        original_len = len(db["reminders"])
        db["reminders"] = [r for r in db["reminders"] if r["id"] != reminder_id]

        if len(db["reminders"]) < original_len:
            await save_db(db)
            job = scheduler.get_job(f"reminder_{reminder_id}")
            if job:
                job.remove()
            await update.message.reply_text(f"Reminder #{reminder_id} deleted.")
        else:
            await update.message.reply_text(f"Reminder #{reminder_id} not found.")


@authorized
async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clear all completed reminders."""
    async with _db_lock:
        db = await load_db()
        before = len(db["reminders"])
        db["reminders"] = [
            r for r in db["reminders"] if r.get("status") != "done"
        ]
        cleared = before - len(db["reminders"])
        await save_db(db)

    await update.message.reply_text(f"Cleared {cleared} completed reminder(s).")


@authorized
async def cmd_followup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create a client follow-up reminder.
    Usage: /followup <client_name> <days> <note>
    """
    if not context.args or len(context.args) < 3:
        await update.message.reply_text(
            "Usage: `/followup <client> <days> <note>`\n"
            "Example: `/followup Gerhard 3 Send revised fabric samples`",
            parse_mode="Markdown",
        )
        return

    client = context.args[0]
    try:
        days = int(context.args[1])
    except ValueError:
        await update.message.reply_text("Days must be a number.")
        return

    note = " ".join(context.args[2:])
    trigger_time = datetime.now(TIMEZONE) + timedelta(days=days)
    # Default to 10 AM on the target day
    trigger_time = trigger_time.replace(hour=10, minute=0, second=0, microsecond=0)

    async with _db_lock:
        db = await load_db()
        reminder = {
            "id": db["next_id"],
            "text": f"Follow up with {client}: {note}",
            "time": trigger_time.isoformat(),
            "status": "active",
            "tag": "followup",
            "client": client,
            "created_at": datetime.now(TIMEZONE).isoformat(),
        }
        db["reminders"].append(reminder)
        db["next_id"] += 1
        await save_db(db)

    schedule_reminder(context.bot, update.effective_chat.id, reminder)

    await update.message.reply_text(
        f"*Follow-up scheduled*\n\n"
        f"Client: {_escape_markdown(client)}\n"
        f"When: {trigger_time.strftime('%b %d, %I:%M %p')} ({days} days)\n"
        f"Note: _{_escape_markdown(note)}_",
        parse_mode="Markdown",
    )


@authorized
async def cmd_every(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create recurring reminders.

    Usage:
        /every daily 9am check production status
        /every weekdays 10am review inbox
        /every weekly monday 9am team sync
        /every monthly 1 10am send monthly report
    """
    if not context.args or len(context.args) < 3:
        await update.message.reply_text(
            "Usage:\n"
            "`/every daily 9am <text>`\n"
            "`/every weekdays 10am <text>`\n"
            "`/every weekly monday 9am <text>`\n"
            "`/every monthly 1 10am <text>`",
            parse_mode="Markdown",
        )
        return

    recurrence = context.args[0].lower()
    now = datetime.now(TIMEZONE)

    if recurrence == "daily":
        time_str = context.args[1]
        text = " ".join(context.args[2:])
        dt, _ = parse_time_expression(f"today {time_str}")
        if not dt:
            await update.message.reply_text("Couldn't parse time.")
            return
        if dt <= now:
            dt += timedelta(days=1)

    elif recurrence == "weekdays":
        time_str = context.args[1]
        text = " ".join(context.args[2:])
        dt, _ = parse_time_expression(f"today {time_str}")
        if not dt:
            await update.message.reply_text("Couldn't parse time.")
            return
        # Move to next weekday if needed
        while dt <= now or dt.weekday() >= 5:
            dt += timedelta(days=1)

    elif recurrence == "weekly":
        if len(context.args) < 4:
            await update.message.reply_text(
                "Usage: `/every weekly monday 9am <text>`",
                parse_mode="Markdown",
            )
            return
        day_name = context.args[1]
        time_str = context.args[2]
        text = " ".join(context.args[3:])
        dt, _ = parse_time_expression(f"{day_name} {time_str}")
        if not dt:
            await update.message.reply_text("Couldn't parse day/time.")
            return

    elif recurrence == "monthly":
        if len(context.args) < 4:
            await update.message.reply_text(
                "Usage: `/every monthly 1 9am <text>`", parse_mode="Markdown"
            )
            return
        try:
            day_of_month = int(context.args[1])
        except ValueError:
            await update.message.reply_text("Day must be a number.")
            return
        if day_of_month < 1 or day_of_month > 31:
            await update.message.reply_text("Day must be between 1 and 31.")
            return
        time_str = context.args[2]
        text = " ".join(context.args[3:])
        parsed = parse_time_expression(f"today {time_str}")
        dt = parsed[0]
        if not dt:
            await update.message.reply_text("Couldn't parse time.")
            return
        # Clamp day to max valid day for current month
        max_day = calendar.monthrange(dt.year, dt.month)[1]
        clamped_day = min(day_of_month, max_day)
        dt = dt.replace(day=clamped_day)
        if dt <= now:
            month = dt.month + 1
            year = dt.year
            if month > 12:
                month = 1
                year += 1
            max_day = calendar.monthrange(year, month)[1]
            clamped_day = min(day_of_month, max_day)
            dt = dt.replace(year=year, month=month, day=clamped_day)

    else:
        await update.message.reply_text(
            "Recurrence must be: daily, weekdays, weekly, or monthly."
        )
        return

    if not text:
        await update.message.reply_text("Please include reminder text.")
        return

    async with _db_lock:
        db = await load_db()
        reminder = {
            "id": db["next_id"],
            "text": text,
            "time": dt.isoformat(),
            "status": "active",
            "recurrence": recurrence,
            "created_at": datetime.now(TIMEZONE).isoformat(),
        }
        db["reminders"].append(reminder)
        db["next_id"] += 1
        await save_db(db)

    schedule_reminder(context.bot, update.effective_chat.id, reminder)

    await update.message.reply_text(
        f"*Recurring reminder set*\n\n"
        f"Frequency: {recurrence}\n"
        f"Next: {dt.strftime('%b %d, %I:%M %p')}\n"
        f"Task: _{_escape_markdown(text)}_",
        parse_mode="Markdown",
    )


# --- Natural Language Message Handler ----------------------------------------

@authorized
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Parse natural language messages to create reminders.

    Supported formats:
    - "remind me in 30 min to call supplier"
    - "tomorrow 10am send pricing to client"
    - "Friday 3pm review samples"
    - "in 2 hours check oven"
    """
    text = update.message.text.strip()
    if not text:
        return

    # Strip "remind me" / "reminder" prefix if present
    cleaned = re.sub(
        r"^(remind\s+me\s+|reminder\s+)", "", text, flags=re.IGNORECASE
    ).strip()

    # Try to parse: first token(s) as time, rest as reminder text
    dt, remainder = parse_time_expression(cleaned)

    if dt is None:
        await update.message.reply_text(
            "I couldn't understand the time. Try:\n\n"
            "- `in 30 min call supplier`\n"
            "- `tomorrow 10am send pricing`\n"
            "- `Friday 3pm review samples`\n"
            "- `March 10 9am trade fair prep`\n\n"
            "Or use `/help` for all commands.",
            parse_mode="Markdown",
        )
        return

    # The reminder text is either the remainder after time parsing,
    # or we need to extract it from the original message
    if remainder:
        reminder_text = remainder
    else:
        # Try to get text after the time expression
        # Remove common prepositions
        reminder_text = re.sub(
            r"^(to|that|about)\s+", "", cleaned, flags=re.IGNORECASE
        )
        # If it's the same as cleaned, use the full text
        if reminder_text == cleaned:
            reminder_text = text

    # Clean up "to " prefix
    reminder_text = re.sub(
        r"^to\s+", "", reminder_text, flags=re.IGNORECASE
    ).strip()

    if not reminder_text or reminder_text == text.lower():
        reminder_text = text  # Use original text as-is

    async with _db_lock:
        db = await load_db()
        reminder = {
            "id": db["next_id"],
            "text": reminder_text,
            "time": dt.isoformat(),
            "status": "active",
            "created_at": datetime.now(TIMEZONE).isoformat(),
        }
        db["reminders"].append(reminder)
        db["next_id"] += 1
        await save_db(db)

    schedule_reminder(context.bot, update.effective_chat.id, reminder)

    # Calculate relative time for confirmation
    now = datetime.now(TIMEZONE)
    delta = dt - now
    if delta.total_seconds() < 3600:
        relative = f"{int(delta.total_seconds() / 60)} minutes"
    elif delta.total_seconds() < 86400:
        hours = delta.total_seconds() / 3600
        relative = f"{hours:.1f} hours"
    else:
        relative = f"{delta.days} day(s)"

    await update.message.reply_text(
        f"*Reminder #{reminder['id']} set*\n\n"
        f"{_escape_markdown(reminder_text)}\n"
        f"{dt.strftime('%b %d, %I:%M %p IST')} (in ~{relative})",
        parse_mode="Markdown",
    )


# --- Callback Handler (Inline Buttons) --------------------------------------

@authorized
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle inline button presses (done, snooze)."""
    query = update.callback_query
    await query.answer()

    data = query.data

    try:
        if data.startswith("done_"):
            reminder_id = int(data.split("_")[1])
            async with _db_lock:
                db = await load_db()
                for r in db["reminders"]:
                    if r["id"] == reminder_id:
                        r["status"] = "done"
                        r["completed_at"] = datetime.now(TIMEZONE).isoformat()
                        await save_db(db)
                        job = scheduler.get_job(f"reminder_{reminder_id}")
                        if job:
                            job.remove()
                        await query.edit_message_text(
                            f"*Done:* _{_escape_markdown(r['text'])}_\n"
                            f"Completed at"
                            f" {datetime.now(TIMEZONE).strftime('%I:%M %p')}",
                            parse_mode="Markdown",
                        )
                        return
            await query.edit_message_text("Reminder not found.")

        elif data.startswith("snooze_"):
            parts = data.split("_")
            if len(parts) < 3:
                await query.edit_message_text("Invalid snooze data.")
                return
            reminder_id = int(parts[1])
            minutes = int(parts[2])
            async with _db_lock:
                db = await load_db()
                for r in db["reminders"]:
                    if r["id"] == reminder_id:
                        new_time = datetime.now(TIMEZONE) + timedelta(
                            minutes=minutes
                        )
                        r["time"] = new_time.isoformat()
                        await save_db(db)
                        schedule_reminder(
                            context.bot, query.message.chat_id, r
                        )
                        if minutes >= 1440:
                            snooze_label = f"{minutes // 1440} day(s)"
                        elif minutes >= 60:
                            snooze_label = f"{minutes // 60} hour(s)"
                        else:
                            snooze_label = f"{minutes} min"
                        await query.edit_message_text(
                            f"*Snoozed:*"
                            f" _{_escape_markdown(r['text'])}_\n"
                            f"New time:"
                            f" {new_time.strftime('%b %d, %I:%M %p')}"
                            f" (+{snooze_label})",
                            parse_mode="Markdown",
                        )
                        return
            await query.edit_message_text("Reminder not found.")

    except (ValueError, IndexError) as e:
        logger.warning(f"Malformed callback data '{data}': {e}")
        await query.edit_message_text("Invalid action data.")


# --- Self-Improvement Commands -----------------------------------------------

@authorized
async def cmd_improve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Request an improvement to the bot.
    Usage: /improve <description of what you want>

    Modes:
    - Feature requests -> creates a plugin (safe, hot-loadable)
    - Refactoring/optimization -> patches bot.py (with backup + validation)
    """
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text(
            "Self-improvement engine not loaded.\n"
            "Make sure `self_improve.py` is in the same directory."
        )
        return

    if not ANTHROPIC_API_KEY:
        await update.message.reply_text(
            "`ANTHROPIC_API_KEY` not set.\n\n"
            "To enable self-improvement:\n"
            "`export ANTHROPIC_API_KEY='sk-ant-...'`\n\n"
            "Then restart the bot.",
            parse_mode="Markdown",
        )
        return

    if not context.args:
        await update.message.reply_text(
            "*Self-Improvement Engine*\n\n"
            "Describe what you want changed:\n\n"
            "*Feature additions (creates a plugin):*\n"
            "`/improve add a priority system (high/medium/low)`\n"
            "`/improve add email digest of today's reminders`\n\n"
            "*Code optimization (patches bot.py):*\n"
            "`/improve reduce code size by 20%`\n"
            "`/improve refactor the time parser to be cleaner`\n\n"
            "*Other commands:*\n"
            "`/botstats` -- Code statistics\n"
            "`/botlog` -- Improvement history\n"
            "`/botbackups` -- List backups\n"
            "`/botrollback` -- Undo last change\n"
            "`/botplugins` -- List loaded plugins",
            parse_mode="Markdown",
        )
        return

    request = " ".join(context.args)
    await update.message.reply_text(
        f"Processing improvement request...\n\n"
        f"_{_escape_markdown(request)}_\n\n"
        f"This may take 30-60 seconds.",
        parse_mode="Markdown",
    )

    # Decide: plugin or patch?
    # Keywords that suggest a new feature -> plugin
    feature_keywords = [
        "add", "new", "create", "feature", "implement", "build", "include",
        "support",
    ]
    # Keywords that suggest modification -> patch
    patch_keywords = [
        "reduce", "shrink", "optimize", "refactor", "fix", "remove", "clean",
        "simplify", "merge", "rewrite",
    ]

    request_lower = request.lower()
    is_feature = any(kw in request_lower for kw in feature_keywords)
    is_patch = any(kw in request_lower for kw in patch_keywords)

    current_code = BOT_FILE.read_text()

    if is_feature and not is_patch:
        # Generate plugin
        code, name, msg = await generate_plugin(request, current_code)
        if code is None:
            await update.message.reply_text(
                f"Plugin generation failed:\n{msg}"
            )
            return

        success, apply_msg = await apply_plugin(code, name, request)
        if not success:
            await update.message.reply_text(
                f"Plugin installation failed:\n{apply_msg}"
            )
            return

        # Preview the generated code (first 30 lines)
        preview = "\n".join(code.splitlines()[:30])
        await update.message.reply_text(
            f"*Plugin created: `{name}`*\n\n"
            f"Request: _{_escape_markdown(request)}_\n\n"
            f"*Preview:*\n```python\n{preview}\n```\n\n"
            f"Restart required to load the plugin.\n"
            f"The bot will restart now...",
            parse_mode="Markdown",
        )
        # Give Telegram time to deliver the message
        await asyncio.sleep(2)
        restart_bot()
    else:
        # Generate patch
        new_code, msg = await generate_patch(request, current_code)
        if new_code is None:
            await update.message.reply_text(
                f"Patch generation failed:\n{msg}"
            )
            return

        # Show diff stats
        old_lines = len(current_code.splitlines())
        new_lines = len(new_code.splitlines())
        old_size = len(current_code.encode())
        new_size = len(new_code.encode())
        size_delta = new_size - old_size
        size_pct = (size_delta / old_size) * 100 if old_size > 0 else 0

        # Ask for confirmation
        keyboard = [
            [
                InlineKeyboardButton(
                    "Apply", callback_data="improve_apply"
                ),
                InlineKeyboardButton(
                    "Discard", callback_data="improve_discard"
                ),
            ],
            [
                InlineKeyboardButton(
                    "Preview Code", callback_data="improve_preview"
                ),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        sign = "+" if size_delta >= 0 else ""
        await update.message.reply_text(
            f"*Patch Ready*\n\n"
            f"Request: _{_escape_markdown(request)}_\n\n"
            f"*Changes:*\n"
            f"  Lines: {old_lines} -> {new_lines}\n"
            f"  Size: {old_size:,}B -> {new_size:,}B"
            f" ({sign}{size_pct:.1f}%)\n\n"
            f"Apply this change? A backup will be created automatically.",
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )

        # Store the pending patch in context for the callback handler
        context.chat_data["pending_patch"] = {
            "code": new_code,
            "request": request,
        }


@authorized
async def handle_improve_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE,
):
    """Handle improve confirmation buttons."""
    query = update.callback_query
    await query.answer()

    data = query.data

    if data == "improve_apply":
        pending = context.chat_data.get("pending_patch")
        if not pending:
            await query.edit_message_text("No pending patch found. Try again.")
            return

        success, msg = await apply_patch(pending["code"], pending["request"])
        del context.chat_data["pending_patch"]

        if not success:
            await query.edit_message_text(f"Patch failed: {msg}")
            return

        await query.edit_message_text(
            f"*Patch applied successfully!*\n\n"
            f"{msg}\n\n"
            f"The bot will restart now to load the changes...",
            parse_mode="Markdown",
        )
        await asyncio.sleep(2)
        restart_bot()

    elif data == "improve_discard":
        context.chat_data.pop("pending_patch", None)
        await query.edit_message_text("Patch discarded. No changes made.")

    elif data == "improve_preview":
        pending = context.chat_data.get("pending_patch")
        if not pending:
            await query.edit_message_text("No pending patch found.")
            return
        # Show first 50 lines of the patch
        preview = "\n".join(pending["code"].splitlines()[:50])
        # Telegram has 4096 char limit -- truncate if needed
        if len(preview) > 3500:
            preview = preview[:3500] + "\n... (truncated)"
        await query.message.reply_text(
            f"*Code Preview (first 50 lines):*\n```python\n{preview}\n```",
            parse_mode="Markdown",
        )


@authorized
async def cmd_botstats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show bot code statistics."""
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text("Self-improvement engine not loaded.")
        return

    stats = get_bot_stats()
    api_status = "Connected" if stats["has_api_key"] else "Not set"
    await update.message.reply_text(
        f"*Bot Statistics*\n\n"
        f"  Size: {stats['bot_size_bytes']:,} bytes\n"
        f"  Lines: {stats['bot_lines']:,}\n"
        f"  Functions: {stats['function_count']}\n"
        f"  Plugins: {stats['plugin_count']}\n"
        f"  Backups: {stats['backup_count']}\n"
        f"  Improvements: {stats['improvement_count']}\n"
        f"  API Key: {api_status}",
        parse_mode="Markdown",
    )


@authorized
async def cmd_botlog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show improvement history."""
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text("Self-improvement engine not loaded.")
        return

    history = get_improvement_history()
    if not history:
        await update.message.reply_text("No improvements applied yet.")
        return

    lines = ["*Improvement History:*\n"]
    for i, entry in enumerate(history[-10:], 1):  # Last 10
        ts = entry.get("timestamp", "?")[:16]
        typ = entry.get("type", "?").upper()
        req = entry.get("request", "?")[:60]
        status = entry.get("status", "?")
        lines.append(
            f"  `{i}.` \\[{typ}] {ts}\n"
            f"     _{_escape_markdown(req)}_\n"
            f"     Status: {status}\n"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@authorized
async def cmd_botbackups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List available backups."""
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text("Self-improvement engine not loaded.")
        return

    backups = list_backups()
    if not backups:
        await update.message.reply_text("No backups available.")
        return

    lines = ["*Available Backups:*\n"]
    for i, b in enumerate(backups[:10], 1):
        size_kb = b["size"] / 1024
        lines.append(f"  `{i}.` {b['filename']} ({size_kb:.1f} KB)")
    lines.append(f"\nUse `/botrollback <number>` to restore.")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@authorized
async def cmd_botrollback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Rollback to a previous backup."""
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text("Self-improvement engine not loaded.")
        return

    backups = list_backups()
    if not backups:
        await update.message.reply_text("No backups available.")
        return

    if not context.args:
        # Default: rollback to most recent
        idx = 0
    else:
        try:
            idx = int(context.args[0]) - 1
        except ValueError:
            await update.message.reply_text(
                "Usage: `/botrollback <number>`", parse_mode="Markdown"
            )
            return

    if idx < 0 or idx >= len(backups):
        await update.message.reply_text(
            f"Invalid backup number. Use 1-{len(backups)}."
        )
        return

    target = backups[idx]
    success = rollback(Path(target["path"]))

    if success:
        await update.message.reply_text(
            f"*Rolled back to:*\n`{target['filename']}`\n\n"
            f"The bot will restart now...",
            parse_mode="Markdown",
        )
        await asyncio.sleep(2)
        restart_bot()
    else:
        await update.message.reply_text(
            "Rollback failed. Backup file may be missing."
        )


@authorized
async def cmd_botplugins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List installed plugins."""
    if not SELF_IMPROVE_AVAILABLE:
        await update.message.reply_text("Self-improvement engine not loaded.")
        return

    plugins_dir = Path(__file__).parent / "plugins"
    if not plugins_dir.exists():
        await update.message.reply_text("No plugins directory found.")
        return

    plugins = [f for f in plugins_dir.glob("*.py") if not f.name.startswith("_")]
    if not plugins:
        await update.message.reply_text("No plugins installed.")
        return

    lines = ["*Installed Plugins:*\n"]
    for p in sorted(plugins):
        size = p.stat().st_size
        lines.append(f"  - `{p.name}` ({size:,} bytes)")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# --- Application Setup -------------------------------------------------------

async def post_init(application: Application):
    """Re-schedule all active reminders on bot startup."""
    db = await load_db()
    chat_id = AUTHORIZED_USER_ID  # Send reminders to the authorized user
    now = datetime.now(TIMEZONE)
    count = 0

    for r in db["reminders"]:
        if r.get("status") == "done":
            continue

        trigger_time = datetime.fromisoformat(r["time"])
        if trigger_time.tzinfo is None:
            trigger_time = trigger_time.replace(tzinfo=TIMEZONE)

        if trigger_time > now:
            schedule_reminder(application.bot, chat_id, r)
            count += 1
        elif r.get("recurrence"):
            # Advance recurring reminders past missed cycles to the next
            # future occurrence, then schedule normally.
            while trigger_time <= now:
                trigger_time = compute_next_recurrence(
                    trigger_time, r["recurrence"]
                )
            r["time"] = trigger_time.isoformat()
            schedule_reminder(application.bot, chat_id, r)
            count += 1
        else:
            # Missed non-recurring reminder -- send immediately
            try:
                await send_reminder(
                    application.bot, chat_id, r["id"], r["text"],
                    r.get("recurrence"),
                )
            except Exception as e:
                logger.error(
                    f"Failed to send missed reminder #{r['id']}: {e}"
                )
            count += 1

    # Persist any updated recurrence times
    await save_db(db)
    logger.info(f"Restored {count} reminder(s) on startup.")


def main():
    """Start the bot."""
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("=" * 60)
        print("ERROR: Set your BOT_TOKEN!")
        print("1. Message @BotFather on Telegram")
        print("2. Create a new bot with /newbot")
        print("3. Copy the token and set it:")
        print("   export BOT_TOKEN='your_token_here'")
        print("   export TELEGRAM_USER_ID='your_user_id'")
        print("=" * 60)
        return

    if AUTHORIZED_USER_ID == 0:
        print("=" * 60)
        print("WARNING: TELEGRAM_USER_ID is not set!")
        print("The bot will deny all access until configured.")
        print("   export TELEGRAM_USER_ID='your_user_id'")
        print("=" * 60)

    # Start the scheduler
    scheduler.start()

    # Build application
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Register handlers
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("followup", cmd_followup))
    app.add_handler(CommandHandler("every", cmd_every))

    # Self-improvement handlers
    if SELF_IMPROVE_AVAILABLE:
        app.add_handler(CommandHandler("improve", cmd_improve))
        app.add_handler(CommandHandler("botstats", cmd_botstats))
        app.add_handler(CommandHandler("botlog", cmd_botlog))
        app.add_handler(CommandHandler("botbackups", cmd_botbackups))
        app.add_handler(CommandHandler("botrollback", cmd_botrollback))
        app.add_handler(CommandHandler("botplugins", cmd_botplugins))
        # Improve callbacks (must come before generic callback handler)
        app.add_handler(
            CallbackQueryHandler(
                handle_improve_callback, pattern=r"^improve_"
            )
        )
        # Load plugins
        loaded = load_plugins(app)
        if loaded:
            print(f"Loaded plugins: {', '.join(loaded)}")

    app.add_handler(CallbackQueryHandler(handle_callback))
    # Natural language handler -- must be last
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    print("Reminder Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
