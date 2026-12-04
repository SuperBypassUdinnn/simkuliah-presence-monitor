"""Purpose: Adaptive poller engine coordinating schedule-aware polling and notifications.
Data & Logic Flow: Periodically polls Simkuliah, parses schedule, evaluates state machine, and triggers ntfy alerts.
Key Components: AdaptivePoller, calculate_next_poll_interval
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, time, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.core.database import DatabaseRepository
from app.core.time_zone import naive_wib_now
from app.services.ntfy_service import NtfyDispatcher
from app.services.presence_confirmer import confirm_meeting_on_simkuliah
from app.services.simkuliah_client import SimkuliahClient
from app.services.simkuliah_parser import (
    ParsedMeetingStatus,
    ParsedScheduleItem,
    parse_attendance_cards,
    parse_daily_schedule,
    parse_meeting_matrix,
)
from app.services.state_machine import (
    NotificationLevel,
    evaluate_notification_state,
    rank_for_level,
)

logger = logging.getLogger(__name__)

# Default idle interval (2 hours) — matches the application settings default.
_DEFAULT_IDLE_INTERVAL_SECONDS = 7200

# Exponential backoff tuning.
_BASE_BACKOFF_SECONDS = 30
_MAX_BACKOFF_SECONDS = 300

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _page_title(html: str) -> str:
    """Return the page's ``<title>`` text (truncated) for tick telemetry.

    Distinguishes at a glance which page a "successful" fetch actually
    returned (login page, dashboard, schedule matrix) without shipping the
    HTML anywhere.
    """
    match = _TITLE_RE.search(html)
    if not match:
        return ""
    return " ".join(match.group(1).split())[:120]


def compute_effective_lecture_times(
    base_start: time,
    base_end: time,
    customization: dict[str, Any] | None,
    base_date: datetime.date,
) -> tuple[time, time]:
    """Calculate effective start and end times applying absolute or relative overrides.

    Handles midnight crossings safely without ValueError on time arithmetic.
    """
    if not customization:
        return base_start, base_end

    custom_start = customization.get("custom_start_time")
    custom_end = customization.get("custom_end_time")
    if custom_start and custom_end:
        try:
            s_time = (
                custom_start
                if isinstance(custom_start, time)
                else time.fromisoformat(str(custom_start))
            )
            e_time = (
                custom_end if isinstance(custom_end, time) else time.fromisoformat(str(custom_end))
            )
            return s_time, e_time
        except ValueError:
            pass

    offset_minutes = int(customization.get("time_offset_minutes") or 0)
    if offset_minutes != 0:
        start_dt = datetime.combine(base_date, base_start) + timedelta(minutes=offset_minutes)
        end_dt = datetime.combine(base_date, base_end) + timedelta(minutes=offset_minutes)
        return start_dt.time(), end_dt.time()

    return base_start, base_end


def calculate_next_poll_interval(
    now: datetime,
    active_lectures: list[tuple[time, time]],
    *,
    upcoming_reminders: list[datetime] | None = None,
    min_idle_interval_seconds: int = _DEFAULT_IDLE_INTERVAL_SECONDS,
) -> int:
    """Return the recommended poll interval in seconds.

    Args:
        now: Current time.
        active_lectures: List of ``(start_time, end_time)`` tuples for today's
            lectures.
        upcoming_reminders: Optional list of reminder datetimes before classes.
        min_idle_interval_seconds: Minimum interval returned when idle
            (default 7200 seconds / 2 hours).

    Returns:
        60 when within an active lecture, 120 when within pre-class
        observation (10 minutes before a lecture starts), or the time until
        the next pre-class observation window or advance reminder (capped at
        ``min_idle_interval_seconds``) so an idle tick never oversleeps past
        an upcoming lecture's start, reminder, and attendance window.
    """
    now_time = now.time()

    for start_time, end_time in active_lectures:
        # Active lecture (inclusive of both boundaries).
        if start_time <= end_time:
            if start_time <= now_time <= end_time:
                return 60
        else:
            if now_time >= start_time or now_time <= end_time:
                return 60

    upcoming_waits: list[int] = []
    for start_time, _end_time in active_lectures:
        # Pre-class observation window: [start - 10m, start).
        pre_class_dt = datetime.combine(now.date(), start_time) - timedelta(minutes=10)
        pre_class_start = pre_class_dt.time()
        if pre_class_start <= now_time < start_time:
            return 120
        if now < pre_class_dt:
            upcoming_waits.append(max(60, int((pre_class_dt - now).total_seconds())))

    if upcoming_reminders:
        for rem_dt in upcoming_reminders:
            if now < rem_dt:
                upcoming_waits.append(max(60, int((rem_dt - now).total_seconds())))

    if upcoming_waits:
        return min(min_idle_interval_seconds, min(upcoming_waits))

    return min_idle_interval_seconds


class AdaptivePoller:
    """Async background poller backed by APScheduler ``AsyncIOScheduler``.

    Coordinates one polling cycle per tick:

      1. Fetch today's schedule from Simkuliah (with exponential backoff on
         server errors).
      2. Parse the schedule HTML.
      3. Upsert parsed schedules into the database repository.
      4. Parse per-meeting attendance status.
      5. Evaluate the notification state machine per meeting (tracking the
         last notified level so notifications never repeat/regress).
      6. Dispatch ntfy notifications for non-suppressed states.
      7. Reschedule the APScheduler job to the computed adaptive interval.

    Args:
        client: Simkuliah HTTP client.
        repo: Database repository.
        dispatcher: ntfy dispatcher.
        scheduler: APScheduler asyncio scheduler.
        base_backoff_seconds: Initial backoff seconds on a server error
            (default 30).
        max_backoff_seconds: Backoff ceiling in seconds (default 300).
    """

    def __init__(
        self,
        client: SimkuliahClient,
        repo: DatabaseRepository,
        dispatcher: NtfyDispatcher,
        scheduler: AsyncIOScheduler,
        *,
        base_backoff_seconds: int = _BASE_BACKOFF_SECONDS,
        max_backoff_seconds: int = _MAX_BACKOFF_SECONDS,
    ) -> None:
        self.client = client
        self.repo = repo
        self.dispatcher = dispatcher
        self.scheduler = scheduler
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        # Consecutive fetch failures; drives exponential backoff.
        self.consecutive_failures: int = 0
        # Completion time of the last successful sync cycle; surfaced by the
        # health endpoint so clients can detect stale Simkuliah data.
        self.last_success_at: datetime | None = None
        # Per-stage telemetry of the most recent tick (html size, parsed
        # counts, per-stage errors); surfaced by the health endpoint so a
        # "successful fetch that persists nothing" is visible without
        # backend log access.
        self.last_tick: dict[str, Any] = {}
        # Last notified notification level per schedule_id / course_code (monotonic guard).
        self._last_levels: dict[int | str, NotificationLevel | None] = {}
        # Highest dispatched state rank per Supabase meeting id, loaded from
        # notification_logs at tick start so restarted pollers do not re-fire
        # notifications a previous instance already sent.
        self._notified_ranks: dict[int, int] = {}
        self._tick_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _current_backoff_seconds(self) -> int:
        """Return the current exponential backoff in seconds."""
        return min(
            self.max_backoff_seconds,
            self.base_backoff_seconds * (2 ** max(0, self.consecutive_failures - 1)),
        )

    def _reschedule(self, interval_seconds: int) -> None:
        """Reschedule the recurring poll job to ``interval_seconds``.

        No-op when the job already carries the requested interval.
        """
        job = self.scheduler.get_job("adaptive_poller_tick")
        if job is not None:
            try:
                current_interval = job.trigger.interval  # type: ignore[attr-defined]
            except AttributeError:
                current_interval = None
            if current_interval in (interval_seconds, timedelta(seconds=interval_seconds)):
                return
        self.scheduler.reschedule_job(
            "adaptive_poller_tick",
            trigger=IntervalTrigger(seconds=interval_seconds),
        )

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Start the scheduler and register the recurring poll job."""
        try:
            from app.config import settings

            interval = settings.POLL_IDLE_INTERVAL_SECONDS
        except Exception:  # noqa: BLE001 - offline/test environment
            interval = _DEFAULT_IDLE_INTERVAL_SECONDS

        self.scheduler.add_job(
            self._tick,
            "interval",
            seconds=interval,
            id="adaptive_poller_tick",
            replace_existing=True,
            next_run_time=datetime.now(),
        )
        self.scheduler.start()

    async def stop(self) -> None:
        """Shut down the scheduler."""
        self.scheduler.shutdown()

    async def trigger_if_stale(self, max_age_seconds: int = 30) -> bool:
        """Run an immediate poll cycle when the last successful sync is older
        than ``max_age_seconds`` (or has never completed).

        Used by ``GET /api/v1/health?sync=true`` so opening or refreshing the
        client wakes a sleeping poller immediately instead of waiting for an
        idle timer. Returns ``True`` when a fresh sync completed during this
        call (either executed here or awaited while an in-flight tick wrapped
        up).
        """
        before = self.last_success_at
        if before is not None and (datetime.now() - before).total_seconds() < max_age_seconds:
            return False
        async with self._tick_lock:
            current = self.last_success_at
            if current is not None and (datetime.now() - current).total_seconds() < max_age_seconds:
                # Another tick finished while we waited on the lock.
                return current != before
            await self._run_tick()
        return self.last_success_at != before

    # ------------------------------------------------------------------ #
    # Polling tick
    # ------------------------------------------------------------------ #

    async def _tick(self) -> None:
        """Run a single polling cycle serialized by ``_tick_lock``."""
        async with self._tick_lock:
            await self._run_tick()

    async def _run_tick(self) -> None:
        """Execute one full polling cycle."""
        if not await self._ensure_session():
            # No session and login failed: back off and retry next tick.
            self.consecutive_failures += 1
            await asyncio.sleep(self._current_backoff_seconds())
            return

        # Fetch today's schedule, backing off exponentially on server errors.
        html = ""
        try:
            html = await self.client.fetch_today_schedule()
        except Exception as exc:  # noqa: BLE001 - network failure backs off
            logger.warning("schedule fetch failed: %s", exc)
            self.consecutive_failures += 1
            await asyncio.sleep(self._current_backoff_seconds())
            return

        if not html:
            # Empty body is either a genuine 500/502/504 server error or a
            # sessionless 307 redirect to the login page (which carries an
            # empty body): re-authenticate unconditionally and retry once
            # before counting a failure. A lost or stale session recovers
            # here; a real server outage fails again and backs off below.
            if not await self._ensure_session(force=True):
                self.consecutive_failures += 1
                await asyncio.sleep(self._current_backoff_seconds())
                return
            try:
                html = await self.client.fetch_today_schedule()
            except Exception as exc:  # noqa: BLE001 - network failure backs off
                logger.warning("schedule fetch failed: %s", exc)
                self.consecutive_failures += 1
                await asyncio.sleep(self._current_backoff_seconds())
                return

        if not html:
            # Empty body indicates a 500/502/504 server error from the client.
            logger.warning("schedule fetch returned empty body (server error)")
            self.consecutive_failures += 1
            await asyncio.sleep(self._current_backoff_seconds())
            return

        # Successful fetch: reset backoff state.
        self.consecutive_failures = 0
        self.last_tick = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "html_bytes": len(html),
            "page_title": _page_title(html),
        }
        # Keep the fetched HTML so per-meeting data can be parsed without
        # refetching (which would double-count the schedule fetch).
        self._last_schedule_html = html
        # The dashboard must be re-fetched every tick: caching it across
        # ticks froze open-presence state at whatever the first tick saw.
        self._last_dashboard_html = None

        # Parse and persist the schedule. A failure here used to crash the
        # tick silently (APScheduler logged it while the health endpoint
        # still reported the fetch as successful); record it instead so the
        # health endpoint can show exactly where the cycle stopped.
        try:
            items: list[ParsedScheduleItem] = parse_daily_schedule(html)
            self.last_tick["items"] = len(items)
            await self.repo.upsert_schedules(items)
        except Exception as exc:  # noqa: BLE001 - recorded, not raised
            logger.exception("schedule parse/persist failed")
            self.last_tick["error"] = f"parse/persist: {exc}"
            return

        # Sync per-meeting rows (official numbering, per-meeting lecturer,
        # dates, and Simkuliah status) from the same today-page matrix.
        await self._sync_meetings_from_today(html)

        # Fetch global user preferences for default advance reminders.
        user_prefs: dict[str, Any] = {}
        if hasattr(self.repo, "get_user_preferences"):
            try:
                user_prefs = await self.repo.get_user_preferences() or {}
            except Exception as exc:  # noqa: BLE001 - non-fatal
                logger.warning("user preferences fetch failed: %s", exc)
        default_lead = int(user_prefs.get("default_reminder_minutes", 15))

        # Build the list of active lectures and upcoming advance reminders.
        now = naive_wib_now()
        await self._load_notified_ranks(now)

        active_lectures: list[tuple[time, time]] = []
        upcoming_reminders: list[datetime] = []
        course_customizations: dict[str, dict[str, Any] | None] = {}

        for item in items:
            try:
                base_start = time.fromisoformat(item.start_time)
                base_end = time.fromisoformat(item.end_time)
            except ValueError:
                continue

            cust: dict[str, Any] | None = None
            if hasattr(self.repo, "resolve_schedule_id") and hasattr(
                self.repo, "resolve_effective_customization"
            ):
                try:
                    sched_id = await self.repo.resolve_schedule_id(
                        item.course_code, item.class_group
                    )
                    if sched_id is not None:
                        cust = await self.repo.resolve_effective_customization(sched_id)
                except Exception:  # noqa: BLE001 - non-fatal
                    cust = None
            course_customizations[item.course_code] = cust

            eff_start, eff_end = compute_effective_lecture_times(
                base_start, base_end, cust, now.date()
            )
            active_lectures.append((eff_start, eff_end))

            lead = (
                int(cust.get("reminder_lead_minutes"))
                if cust and cust.get("reminder_lead_minutes") is not None
                else default_lead
            )
            if lead > 0:
                rem_dt = datetime.combine(now.date(), eff_start) - timedelta(minutes=lead)
                upcoming_reminders.append(rem_dt)

        # Compute the adaptive interval and reschedule the job accordingly.
        interval = calculate_next_poll_interval(
            now,
            active_lectures,
            upcoming_reminders=upcoming_reminders,
            min_idle_interval_seconds=self._idle_interval(),
        )
        self._reschedule(interval)

        # Evaluate the state machine and dispatch notifications per meeting.
        for item in items:
            start_time = time.fromisoformat(item.start_time)
            end_time = time.fromisoformat(item.end_time)

            # Supabase schedules.id: the only id valid for meetings rows and
            # override lookups. Simkuliah's own jadwal id (carried by the
            # attendance card's konfirmasi button) is a different number and
            # violates the meetings.schedule_id foreign key.
            schedule_id: int | None = None
            # Simkuliah jadwal id, used solely by the confirm_presence action.
            simkuliah_schedule_id: int | None = None
            meeting_no: int | None = None
            is_dosen_open = False
            is_student_present = False
            deadline_at: datetime | None = None

            # Per-meeting attendance status (open/closed, deadline, schedule
            # id, meeting number). Defensive: never crash a tick on failure.
            meeting_status: ParsedMeetingStatus | None = None
            try:
                meeting_status = await self._fetch_meeting_status(item)
            except Exception as exc:  # noqa: BLE001 - never crash a tick
                logger.warning(
                    "meeting status fetch failed for %s: %s",
                    item.course_code,
                    exc,
                )

            if meeting_status is not None:
                simkuliah_schedule_id = meeting_status.schedule_id
                meeting_no = meeting_status.meeting_number
                is_dosen_open = meeting_status.is_open
                is_student_present = meeting_status.is_student_present
                if meeting_status.deadline_time:
                    try:
                        deadline_at = datetime.combine(
                            now.date(),
                            time.fromisoformat(meeting_status.deadline_time),
                        )
                    except ValueError:
                        deadline_at = None

            # Resolve the Supabase schedule row from the course and parsed
            # class group.
            try:
                schedule_id = await self.repo.resolve_schedule_id(
                    item.course_code, item.class_group
                )
            except Exception:  # noqa: BLE001 - non-fatal
                schedule_id = None

            # Persist the live card data.
            if meeting_status is not None and schedule_id is not None and meeting_no is not None:
                try:
                    await self.repo.record_meeting_status(
                        meeting_status,
                        now=now,
                        schedule_id=schedule_id,
                        meeting_number=meeting_no,
                    )
                except Exception as exc:  # noqa: BLE001 - non-fatal
                    logger.warning(
                        "record meeting status failed for %s: %s",
                        item.course_code,
                        exc,
                    )

            # Check the database for an active override on this meeting.
            has_override = False
            meeting_id: int | None = None
            if schedule_id is not None and meeting_no is not None:
                try:
                    meeting_id = await self.repo.resolve_meeting_id(schedule_id, meeting_no)
                    override_type = (
                        await self.repo.get_active_override(meeting_id)
                        if meeting_id is not None
                        else None
                    )
                    has_override = override_type is not None
                except Exception:  # noqa: BLE001 - DB failure is non-fatal
                    logger.warning("override lookup failed for %s P%s", schedule_id, meeting_no)
                    has_override = False

            # Resolve meeting-specific customization if meeting_id is present.
            customization = course_customizations.get(item.course_code)
            if (
                meeting_id is not None
                and schedule_id is not None
                and hasattr(self.repo, "resolve_effective_customization")
            ):
                try:
                    customization = await self.repo.resolve_effective_customization(
                        schedule_id=schedule_id, meeting_id=meeting_id
                    )
                except Exception:  # noqa: BLE001 - non-fatal
                    customization = course_customizations.get(item.course_code)

            eff_start, eff_end = compute_effective_lecture_times(
                start_time, end_time, customization, now.date()
            )
            reminder_lead = (
                int(customization.get("reminder_lead_minutes"))
                if customization and customization.get("reminder_lead_minutes") is not None
                else default_lead
            )
            auto_presence_enabled = (
                bool(customization.get("auto_presence_enabled")) if customization else False
            )

            # A course-level day move (custom_day_of_week) re-anchors the
            # class to another weekday, but the Simkuliah today page still
            # lists the course on its original portal day. Evaluating the
            # state machine there fired reminders and window alerts on a day
            # the class does not happen — the duplicate, wrong-hour
            # notifications reported on v1.2.0. Keep the auto-presence action
            # (it only triggers when a live card is genuinely open) but
            # suppress the scheduled notification escalation.
            custom_dow = customization.get("custom_day_of_week") if customization else None
            class_moved_away = custom_dow is not None and int(custom_dow) - 1 != now.weekday()

            meeting_key: int | str = schedule_id if schedule_id is not None else item.course_code
            last_level = self._last_levels.get(meeting_key)
            if last_level is None and meeting_id is not None:
                last_rank = self._notified_ranks.get(meeting_id)
                if last_rank is not None:
                    for level in NotificationLevel:
                        if rank_for_level(level) == last_rank:
                            last_level = level
                            self._last_levels[meeting_key] = level
                            break

            # Autonomous presence confirmation if lecturer has opened attendance.
            state: NotificationLevel | None = None
            if (
                is_dosen_open
                and not is_student_present
                and auto_presence_enabled
                and not has_override
            ):
                try:
                    await confirm_meeting_on_simkuliah(
                        client=self.client,
                        repo=self.repo,
                        meeting_id=meeting_id,
                        schedule_id=simkuliah_schedule_id,
                        db_schedule_id=schedule_id,
                        meeting_no=meeting_no,
                        course_code=item.course_code,
                        class_group=item.class_group,
                    )
                    state = NotificationLevel.AUTO_CONFIRMED
                    is_student_present = True
                except Exception as exc:  # noqa: BLE001 - non-fatal alert
                    logger.warning(
                        "auto presence confirmation failed for %s: %s",
                        item.course_code,
                        exc,
                    )
                    state = NotificationLevel.AUTO_PRESENCE_FAILED
            elif class_moved_away:
                state = None
            else:
                state = evaluate_notification_state(
                    now=now,
                    start_time=eff_start,
                    end_time=eff_end,
                    is_dosen_open=is_dosen_open,
                    is_student_present=is_student_present,
                    has_override=has_override,
                    last_notified_level=last_level,
                    deadline_at=deadline_at,
                    reminder_lead_minutes=reminder_lead,
                )

            if state is None:
                continue

            # Monotonic guard: never re-dispatch a level equal to (or below)
            # the last notified level for this meeting.
            if last_level is not None and rank_for_level(last_level) >= rank_for_level(state):
                continue

            context: dict[str, Any] = {
                "course_code": item.course_code,
                "course_name": item.course_name,
                "room": item.room,
                "lecturer": item.lecturer,
                "start_time": eff_start.strftime("%H:%M"),
                "lead_minutes": reminder_lead,
                "schedule_id": simkuliah_schedule_id,
                "db_schedule_id": schedule_id,
                "meeting_no": meeting_no,
            }
            if meeting_id is not None:
                context["meeting_id"] = meeting_id
            self.dispatcher.dispatch(state, context)

            self._last_levels[meeting_key] = state
            if meeting_id is not None:
                # Persist the dispatched rank so restarted backend instances
                # do not re-fire this notification.
                try:
                    await self.repo.log_notification(meeting_id, rank_for_level(state))
                    self._notified_ranks[meeting_id] = rank_for_level(state)
                except Exception as exc:  # noqa: BLE001 - non-fatal
                    logger.warning("notification log write failed: %s", exc)

        # Refresh completion timestamp after every meeting's live status has
        # been persisted so on-demand sync callers only unblock once Supabase
        # reflects the latest dashboard state.
        self.last_success_at = datetime.now()

    async def _load_notified_ranks(self, now: datetime) -> None:
        """Refresh the restart-safe notification dedupe map from the database."""
        if not hasattr(self.repo, "list_today_meeting_ids"):
            return
        try:
            ids = await self.repo.list_today_meeting_ids(now)
            self._notified_ranks = await self.repo.load_notified_levels(ids)
        except Exception as exc:  # noqa: BLE001 - non-fatal
            logger.warning("notification rank load failed: %s", exc)

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    async def _ensure_session(self, *, force: bool = False) -> bool:
        """Establish a Simkuliah session, by default only when one is missing.

        The ``ci_session`` cookie lives only in the client's in-memory jar,
        so every deploy or restart starts sessionless; without an explicit
        login every fetch 307-redirects to the login page (empty body) and
        the poller degrades forever. Mock clients expose no real cookie
        jar, so the default is to treat them as authenticated. ``force``
        re-authenticates even when a cookie is present, because a cookie
        can be stale after the server expired it.
        """
        if not force and getattr(self.client, "is_authenticated", True):
            return True
        logger.info("logging in to simkuliah")
        try:
            return await self.client.login()
        except Exception as exc:  # noqa: BLE001 - login failure backs off
            logger.warning("simkuliah login failed: %s", exc)
            return False

    async def _sync_meetings_from_today(self, html: str) -> None:
        """Upsert per-meeting rows from the today-page meeting matrix.

        The today page orders meeting cells by Simkuliah's official meeting
        numbering (verified against the absensi dashboard), so column
        position maps directly to ``meeting_number``. Each cell also carries
        the real meeting date, the per-meeting lecturer (split-semester
        courses change lecturer), and the attendance color. This replaces the
        old semester-matrix sync, whose chronological column order desynced
        meeting numbers by a week whenever a week was skipped.
        """
        try:
            courses = parse_meeting_matrix(html)
            self.last_tick["matrix_courses"] = len(courses)
            if not courses:
                return

            records: list[dict[str, Any]] = []
            for course in courses:
                schedule_id = await self.repo.resolve_schedule_id(
                    course.course_code, course.class_group
                )
                if schedule_id is None:
                    continue
                for meeting in course.meetings:
                    records.append(
                        {
                            "schedule_id": schedule_id,
                            "meeting_number": meeting.meeting_number,
                            "meeting_date": meeting.meeting_date,
                            "lecturer_name": meeting.lecturer,
                            "simkuliah_status": meeting.status,
                        }
                    )
            self.last_tick["meetings_synced"] = len(records)
            await self.repo.upsert_meetings(records)
        except Exception as exc:  # noqa: BLE001 - sync failure is non-fatal
            self.last_tick["matrix_error"] = str(exc)
            logger.warning("meeting matrix sync failed: %s", exc)

    def _idle_interval(self) -> int:
        """Return the configured idle interval in seconds."""
        try:
            from app.config import settings

            return settings.POLL_IDLE_INTERVAL_SECONDS
        except Exception:  # noqa: BLE001 - offline/test environment
            return _DEFAULT_IDLE_INTERVAL_SECONDS

    async def _fetch_meeting_status(self, item: ParsedScheduleItem) -> ParsedMeetingStatus | None:
        """Return the dashboard card matching ``item``'s course, if open.

        The dashboard renders one card per open attendance session; several
        can be open simultaneously, so all cards are parsed and matched by
        course code. Returns ``None`` when the session's presence is closed
        or no card matches.
        """
        dashboard_html = getattr(self, "_last_dashboard_html", None)
        if dashboard_html is None:
            try:
                dashboard_html = await self.client.fetch_dashboard()
            except Exception:  # noqa: BLE001 - never crash a tick
                dashboard_html = ""
            self._last_dashboard_html = dashboard_html or ""

        if not dashboard_html:
            return None
        try:
            cards = parse_attendance_cards(dashboard_html)
        except Exception:  # noqa: BLE001 - parse failure is non-fatal
            return None
        for card in cards:
            if card.course_code and card.course_code == item.course_code:
                return card
        return None
