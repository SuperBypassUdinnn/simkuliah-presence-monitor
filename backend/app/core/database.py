"""Purpose: Supabase PostgreSQL database repository wrapper.
Data & Logic Flow: Manages persistence for course schedules, meeting logs, overrides, and incidents.
Key Components: DatabaseRepository
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import Any

from supabase import create_client

from app.core.time_zone import as_wib, now_wib
from app.models.schemas import OverrideType
from app.services.simkuliah_parser import ParsedMeetingStatus, ParsedScheduleItem

logger = logging.getLogger(__name__)

# Supabase tables written to by this repository.
_TABLE_SCHEDULES = "schedules"
_TABLE_MEETINGS = "meetings"
_TABLE_LOCAL_OVERRIDES = "local_overrides"
_TABLE_INCIDENTS = "incidents"
_TABLE_DEVICE_TOKENS = "device_tokens"
_TABLE_USER_PREFERENCES = "user_preferences"
_TABLE_SCHEDULE_CUSTOMIZATIONS = "schedule_customizations"

# Maximum number of attempts for an intermittent database call.
_MAX_RETRIES = 3

# Fields a meeting-level customization row may override from the course-level
# row. Timing keys are only overlaid when actually set (their column defaults
# 0 / NULL must not mask course-level timing); the per-meeting toggle keys win
# with any non-NULL value, including an explicit ``False``.
_MEETING_TIMING_KEYS = (
    "custom_start_time",
    "custom_end_time",
    "time_offset_minutes",
    "custom_day_of_week",
    "reminder_lead_minutes",
    "reminder_enabled",
)
_MEETING_TOGGLE_KEYS = ("auto_presence_enabled",)


def _merge_customizations(
    course_row: dict[str, Any] | None,
    meeting_row: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge a course-level and a meeting-level customization row.

    The course-level row is the base; the meeting-level row overlays only the
    fields it actually sets. Either side may be ``None``.
    """
    if meeting_row is None:
        return course_row
    if course_row is None:
        return meeting_row

    merged = dict(course_row)
    for key in _MEETING_TIMING_KEYS:
        value = meeting_row.get(key)
        if value:
            merged[key] = value
    for key in _MEETING_TOGGLE_KEYS:
        value = meeting_row.get(key)
        if value is not None:
            merged[key] = value
    return merged


class DatabaseRepository:
    """Async wrapper over the Supabase client with retry logic.

    Args:
        client: An optional Supabase client. When omitted, a real client is
            built from :data:`SUPABASE_URL` and
            :data:`SUPABASE_SERVICE_ROLE_KEY`. Injecting a client (e.g. a
            :class:`unittest.mock.MagicMock`) is the preferred path for
            offline tests.
    """

    def __init__(
        self,
        client: Any = None,
        *,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
    ) -> None:
        if client is not None:
            self.client = client
        else:
            # Imported lazily so importing this module does not require the
            # Supabase environment variables to be present.
            from app.config import settings

            self.client = create_client(
                supabase_url or settings.SUPABASE_URL,
                supabase_key or settings.SUPABASE_SERVICE_ROLE_KEY,
            )

    # ------------------------------------------------------------------ #
    # Override-type validation
    # ------------------------------------------------------------------ #

    def is_valid_override(self, override_type: str) -> bool:
        """Return ``True`` when ``override_type`` is a valid override reason.

        Valid reasons are the members of :class:`OverrideType`: ``izin``,
        ``sakit``, ``alpa``, ``lupa_absen``, and ``dosen_tidak_absen``
        (case-sensitive).
        """
        return override_type in {member.value for member in OverrideType}

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _require_valid_override(self, override_type: str) -> None:
        if not self.is_valid_override(override_type):
            raise ValueError(f"Invalid override type: {override_type!r}")

    async def _with_retry(self, operation: Any, label: str) -> Any:
        last_error: Exception | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                return await asyncio.to_thread(operation)
            except Exception as exc:  # noqa: BLE001 - retry any DB error
                last_error = exc
                logger.warning(
                    "database operation %s failed (attempt %d/%d): %s",
                    label,
                    attempt,
                    _MAX_RETRIES,
                    exc,
                )
        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------------ #
    # Schedules
    # ------------------------------------------------------------------ #
    async def upsert_schedules(self, items: list[ParsedScheduleItem]) -> None:
        """Upsert parsed schedule items into the ``schedules`` table."""

        def operation() -> None:
            payload = [
                {
                    "course_code": item.course_code,
                    "course_name": item.course_name,
                    "class_group": item.class_group,
                    "lecturer_name": item.lecturer,
                    "day_of_week": 1,
                    "start_time": item.start_time,
                    "end_time": item.end_time,
                    "room": item.room,
                    "semester_id": "20261",
                }
                for item in items
            ]
            self.client.table(_TABLE_SCHEDULES).upsert(
                payload, on_conflict="course_code,class_group,semester_id"
            ).execute()

        await self._with_retry(operation, "upsert_schedules")

    # ------------------------------------------------------------------ #
    # Meeting status
    # ------------------------------------------------------------------ #
    async def record_meeting_status(
        self,
        status: ParsedMeetingStatus,
        *,
        now: datetime | None = None,
        schedule_id: int | None = None,
        meeting_number: int | None = None,
    ) -> None:
        """Update one meeting's live attendance status in ``meetings``.

        Only provided fields are written, so a closed session never clears an
        earlier ``lecturer_opened_at``. Requires both ``schedule_id`` and
        ``meeting_number`` — without them the target row is ambiguous and the
        call is skipped.

        The write is an UPDATE on ``(schedule_id, meeting_number)``, not an
        upsert: ``meetings.meeting_date`` is NOT NULL and Postgres validates
        NOT NULL before ON CONFLICT resolution, so a partial upsert payload
        failed on every tick. The matrix sync creates the rows; this only
        refreshes their live state.

        ``schedule_id`` / ``meeting_number`` override the values carried on
        ``status``. Callers must pass the Supabase ``schedules.id`` here:
        the attendance card's id is Simkuliah's own jadwal id, which violates
        the ``meetings.schedule_id`` foreign key and made every live-state
        write fail silently (the app then kept showing "Dosen Belum Melakukan
        Presensi" long after the lecturer opened presence).
        """
        resolved_schedule_id = schedule_id if schedule_id is not None else status.schedule_id
        resolved_meeting_number = (
            meeting_number if meeting_number is not None else status.meeting_number
        )
        if resolved_schedule_id is None or resolved_meeting_number is None:
            return

        # Simkuliah prints wall clocks, so "now" and the deadline must speak
        # WIB regardless of the host's timezone (Render containers run UTC):
        # storing 08:31 as UTC would tell the client the window closes at
        # 15:31 WIB.
        moment = as_wib(now) if now is not None else now_wib()
        payload: dict[str, Any] = {
            "schedule_id": resolved_schedule_id,
            "meeting_number": resolved_meeting_number,
            "last_polled_at": moment.isoformat(),
        }
        if status.deadline_time:
            try:
                hh, mm, ss = (status.deadline_time.split(":") + ["0", "0"])[:3]
                payload["deadline_at"] = moment.replace(
                    hour=int(hh), minute=int(mm), second=int(ss), microsecond=0
                ).isoformat()
            except ValueError:
                logger.warning("unparsable deadline_time %r", status.deadline_time)
        if status.is_open:
            payload["lecturer_opened_at"] = moment.isoformat()
        if status.is_student_present:
            payload["simkuliah_status"] = "hadir"

        def operation() -> None:
            # Update, not upsert: a partial payload cannot be inserted because
            # ``meetings.meeting_date`` is NOT NULL and Postgres validates
            # that before ON CONFLICT resolution. The matrix sync owns row
            # creation, so this only refreshes live state on the existing row.
            updated = (
                self.client.table(_TABLE_MEETINGS)
                .update(payload)
                .eq("schedule_id", resolved_schedule_id)
                .eq("meeting_number", resolved_meeting_number)
                .select("id")
                .execute()
            )
            if not updated.data:
                logger.warning(
                    "meeting row (%s, %s) not found; live state not recorded",
                    resolved_schedule_id,
                    resolved_meeting_number,
                )

        await self._with_retry(operation, "record_meeting_status")

    async def upsert_meetings(self, records: list[dict[str, Any]]) -> None:
        """Bulk-upsert parsed meeting rows on ``(schedule_id, meeting_number)``.

        Each record carries ``schedule_id``, ``meeting_number``,
        ``meeting_date``, ``lecturer_name`` and ``simkuliah_status`` taken
        from the today-page matrix, whose column order matches Simkuliah's
        official meeting numbering.
        """
        if not records:
            return

        def operation() -> None:
            self.client.table(_TABLE_MEETINGS).upsert(
                records,
                on_conflict="schedule_id,meeting_number",
            ).execute()

        await self._with_retry(operation, "upsert_meetings")

    # ------------------------------------------------------------------ #
    # Overrides
    # ------------------------------------------------------------------ #
    async def save_override(self, meeting_id: int, override_type: str, note: str = "") -> None:
        """Save an override for a meeting, rejecting unknown override types.

        Upserts on ``meeting_id`` (the table has a UNIQUE constraint) to match
        the client's semantics: one active override per meeting.
        """
        self._require_valid_override(override_type)

        def operation() -> None:
            payload = {
                "meeting_id": meeting_id,
                "override_type": override_type,
                "note": note,
            }
            self.client.table(_TABLE_LOCAL_OVERRIDES).upsert(
                payload, on_conflict="meeting_id"
            ).execute()

        await self._with_retry(operation, "save_override")

    async def get_active_override(self, meeting_id: int) -> str | None:
        """Return the active override type for a meeting, or ``None``.

        A row's existence means the override is active; the client clears the
        row to remove it.
        """

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_LOCAL_OVERRIDES)
                .select("override_type")
                .eq("meeting_id", meeting_id)
                .execute()
            )
            data = response.data or []
            return data[0].get("override_type") if data else None

        return await self._with_retry(operation, "get_active_override")

    async def resolve_meeting_id(self, schedule_id: int, meeting_no: int) -> int | None:
        """Return the meetings-table id for ``(schedule_id, meeting_no)``."""

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_MEETINGS)
                .select("id")
                .eq("schedule_id", schedule_id)
                .eq("meeting_number", meeting_no)
                .limit(1)
                .execute()
            )
            data = response.data or []
            return data[0].get("id") if data else None

        return await self._with_retry(operation, "resolve_meeting_id")

    async def resolve_schedule_id(self, course_code: str, class_group: str = "A") -> int | None:
        """Return the schedules-table id for a course code + class group."""

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_SCHEDULES)
                .select("id")
                .eq("course_code", course_code)
                .eq("class_group", class_group)
                .limit(1)
                .execute()
            )
            data = response.data or []
            return data[0].get("id") if data else None

        return await self._with_retry(operation, "resolve_schedule_id")

    async def get_meeting_context(self, meeting_id: int) -> dict[str, Any] | None:
        """Fetch one meeting with its parent schedule's course code and class group."""

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_MEETINGS)
                .select(
                    "id,schedule_id,meeting_number,simkuliah_status,"
                    "schedules(id,course_code,class_group)"
                )
                .eq("id", meeting_id)
                .limit(1)
                .execute()
            )
            data = response.data or []
            return data[0] if data else None

        return await self._with_retry(operation, "get_meeting_context")

    async def mark_meeting_present(self, meeting_id: int, *, now: datetime | None = None) -> None:
        """Record confirmed attendance in Supabase after Simkuliah accepted it.

        Clears any local override so the confirmed Simkuliah presence holds
        precedence.
        """
        moment = as_wib(now) if now is not None else now_wib()

        def operation() -> None:
            self.client.table(_TABLE_MEETINGS).update(
                {
                    "simkuliah_status": "hadir",
                    "student_confirmed_at": moment.isoformat(),
                }
            ).eq("id", meeting_id).execute()
            self.client.table(_TABLE_LOCAL_OVERRIDES).delete().eq(
                "meeting_id", meeting_id
            ).execute()

        await self._with_retry(operation, "mark_meeting_present")

    # ------------------------------------------------------------------ #
    # Notification logs (persistent dispatch dedupe)
    # ------------------------------------------------------------------ #

    async def load_notified_levels(self, meeting_ids: list[int]) -> dict[int, int]:
        """Return the highest dispatched ``state_level`` per meeting id.

        Reconstructs the notification state machine's monotonic guard across
        backend restarts (Render redeploys), preventing duplicate pushes for
        meetings whose level was already dispatched by a previous instance.
        """

        def operation() -> Any:
            if not meeting_ids:
                return []
            response = (
                self.client.table("notification_logs")
                .select("meeting_id,state_level")
                .in_("meeting_id", meeting_ids)
                .order("state_level", desc=True)
                .execute()
            )
            return response.data or []

        rows = await self._with_retry(operation, "load_notified_levels")
        best: dict[int, int] = {}
        for row in rows:
            meeting_id = row.get("meeting_id")
            level = row.get("state_level")
            if meeting_id is None or level is None:
                continue
            best[int(meeting_id)] = max(best.get(int(meeting_id), 0), int(level))
        return best

    async def log_notification(
        self, meeting_id: int, state_level: int, *, now: datetime | None = None
    ) -> None:
        """Record a dispatched notification for restart-safe dedupe."""

        def operation() -> None:
            moment = as_wib(now) if now is not None else now_wib()
            self.client.table("notification_logs").insert(
                {
                    "meeting_id": meeting_id,
                    "state_level": state_level,
                    "dispatched_at": moment.isoformat(),
                }
            ).execute()

        await self._with_retry(operation, "log_notification")

    async def list_today_meeting_ids(self, now: datetime | None = None) -> list[int]:
        """Return Supabase meeting ids for today's rows.

        Used to preload restart-safe notification dedupe state. Meetings whose
        id could not be resolved (no dashboard card + no matrix row) stay
        reliant on the in-memory guard only.
        """
        moment = as_wib(now) if now is not None else now_wib()
        date_str = moment.date().isoformat()

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_MEETINGS)
                .select("id")
                .eq("meeting_date", date_str)
                .execute()
            )
            return [row["id"] for row in (response.data or []) if row.get("id") is not None]

        return await self._with_retry(operation, "list_today_meeting_ids")

    # ------------------------------------------------------------------ #
    # Incidents
    # ------------------------------------------------------------------ #
    async def log_incident(self, incident_type: str, status_code: int, snippet: str) -> None:
        """Log an incident into the ``incidents`` table."""

        def operation() -> None:
            payload = {
                "incident_type": incident_type,
                "status_code": status_code,
                "snippet": snippet,
            }
            self.client.table(_TABLE_INCIDENTS).insert(payload).execute()

        await self._with_retry(operation, "log_incident")

    # ------------------------------------------------------------------ #
    # Device tokens (FCM push registry)
    # ------------------------------------------------------------------ #

    async def upsert_device_token(self, token: str, platform: str = "android") -> None:
        """Register a device push token idempotently (by unique token)."""

        def operation() -> Any:
            return (
                self.client.table(_TABLE_DEVICE_TOKENS)
                .upsert(
                    {
                        "token": token,
                        "platform": platform,
                        "last_seen_at": datetime.now(timezone.utc).isoformat(),
                    },
                    on_conflict="token",
                )
                .execute()
            )

        await self._with_retry(operation, "upsert_device_token")

    async def delete_device_token(self, token: str) -> None:
        """Remove a device push token from the registry."""

        def operation() -> Any:
            return self.client.table(_TABLE_DEVICE_TOKENS).delete().eq("token", token).execute()

        await self._with_retry(operation, "delete_device_token")

    def list_device_tokens_sync(self) -> list[str]:
        """Return registered tokens (best-effort, synchronous).

        Used by the FCM dispatcher, which runs on the polling loop and cannot
        await. Any failure yields an empty list so a database hiccup never
        suppresses the ntfy transport.
        """
        try:
            response = (
                self.client.table(_TABLE_DEVICE_TOKENS)
                .select("token")
                .order("last_seen_at", desc=True)
                .limit(500)
                .execute()
            )
            return [row["token"] for row in response.data or []]
        except Exception as exc:  # noqa: BLE001 - best effort only
            logger.warning("device token fetch failed: %s", exc)
            return []

    def prune_device_tokens_sync(self, tokens: list[str]) -> None:
        """Remove tokens FCM reported as unregistered (best-effort)."""
        if not tokens:
            return
        try:
            (self.client.table(_TABLE_DEVICE_TOKENS).delete().in_("token", tokens).execute())
        except Exception as exc:  # noqa: BLE001 - best effort only
            logger.warning("device token prune failed: %s", exc)

    # ------------------------------------------------------------------ #
    # User preferences and schedule customizations
    # ------------------------------------------------------------------ #

    async def get_user_preferences(self, user_id: str = "default_user") -> dict[str, Any]:
        """Return the preference row for ``user_id``, or ``None`` when absent."""

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_USER_PREFERENCES)
                .select("*")
                .eq("user_id", user_id)
                .limit(1)
                .execute()
            )
            data = response.data or []
            return data[0] if data else None

        return await self._with_retry(operation, "get_user_preferences")

    async def upsert_user_preferences(self, preferences: dict[str, Any]) -> dict[str, Any]:
        """Insert or replace the preference row keyed by ``user_id``."""

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_USER_PREFERENCES)
                .upsert(preferences, on_conflict="user_id")
                .execute()
            )
            data = response.data or []
            return data[0] if data else {}

        return await self._with_retry(operation, "upsert_user_preferences")

    async def get_schedule_customizations(
        self, schedule_ids: list[int] | None = None
    ) -> list[dict[str, Any]]:
        """Return schedule customizations, optionally filtered to ``schedule_ids``."""

        def operation() -> Any:
            query = self.client.table(_TABLE_SCHEDULE_CUSTOMIZATIONS).select("*")
            if schedule_ids:
                query = query.in_("schedule_id", schedule_ids)
            response = query.execute()
            return response.data or []

        return await self._with_retry(operation, "get_schedule_customizations")

    async def upsert_schedule_customization(self, customization: dict[str, Any]) -> dict[str, Any]:
        """Insert or update a schedule customization deterministically."""

        def operation() -> Any:
            payload = dict(customization)
            sched_id = payload.get("schedule_id")
            meeting_id = payload.get("meeting_id")
            existing_id = payload.get("id")

            if existing_id is None and sched_id is not None:
                query = (
                    self.client.table(_TABLE_SCHEDULE_CUSTOMIZATIONS)
                    .select("id")
                    .eq("schedule_id", sched_id)
                )
                if meeting_id is None:
                    query = query.is_("meeting_id", "null")
                else:
                    query = query.eq("meeting_id", meeting_id)
                found = query.limit(1).execute()
                if found.data:
                    existing_id = found.data[0].get("id")
                    payload["id"] = existing_id

            table = self.client.table(_TABLE_SCHEDULE_CUSTOMIZATIONS)
            if existing_id is not None:
                # Update the resolved row by primary key. The partial unique
                # indexes cannot serve as an ON CONFLICT target, so the id is
                # the only deterministic arbiter.
                response = table.upsert(payload, on_conflict="id").execute()
            else:
                # No row exists yet: plain insert. The partial unique indexes
                # still reject a concurrent duplicate.
                response = table.insert(payload).execute()
            data = response.data or []
            return data[0] if data else {}

        return await self._with_retry(operation, "upsert_schedule_customization")

    async def delete_schedule_customization(self, customization_id: int) -> bool:
        """Delete a schedule customization by id.

        Return ``True`` when a row was removed, ``False`` when none matched.
        """

        def operation() -> Any:
            response = (
                self.client.table(_TABLE_SCHEDULE_CUSTOMIZATIONS)
                .delete()
                .eq("id", customization_id)
                .execute()
            )
            return bool(response.data)

        return await self._with_retry(operation, "delete_schedule_customization")

    async def resolve_effective_customization(
        self, schedule_id: int, meeting_id: int | None = None
    ) -> dict[str, Any] | None:
        """Resolve the effective customization for a schedule.

        Meeting-level rows (``meeting_id`` set) overlay schedule-level ones
        (``meeting_id`` is NULL) field by field instead of replacing them:
        per-meeting rows written by the auto-presence toggle carry only
        ``auto_presence_enabled``, so returning such a row verbatim used to
        discard the course-level timing (custom times, offset, moved day) and
        the poller evaluated the lecture window at the raw portal times.
        Falls back to ``None`` when no customization exists for the schedule.
        """
        rows = self.get_schedule_customizations([schedule_id])
        if inspect.isawaitable(rows):
            rows = await rows

        course_row: dict[str, Any] | None = None
        meeting_row: dict[str, Any] | None = None
        for row in rows:
            if row.get("schedule_id") != schedule_id:
                continue
            row_meeting_id = row.get("meeting_id")
            if meeting_id is not None and row_meeting_id == meeting_id:
                meeting_row = row
            if row_meeting_id is None and course_row is None:
                course_row = row
        return _merge_customizations(course_row, meeting_row)
