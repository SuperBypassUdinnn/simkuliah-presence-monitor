# F-040 — v1.2.0 Bug Batch: Notifications, Instances, Jadwal Masuk, and UX Polish

- **Status**: In Progress
- **Date**: 2026-12-04
- **Parent Plan**: `.planning/01-architecture-mvp.md`
- **Issues**: owner-reported bug screenshots (no GitHub issue)

## Summary

Seven owner-reported defects from v1.2.0, verified against screenshots and fixed
across the backend poller, the client, and the Android manifest.

1. **Duplicate / wrong-hour presence notifications**: two backend bugs.
   - `resolve_effective_customization` returned a meeting-level row verbatim;
     per-meeting auto-absen rows carry only `auto_presence_enabled`, so the
     course-level timing (custom times, offset) was discarded and the poller
     evaluated those meetings at raw portal times. Fixed with a field-wise
     merge (course row as base, meeting row overlaying only fields it sets).
   - `custom_day_of_week` was never consulted: a course moved to another
     weekday kept receiving the full notification escalation on its original
     portal day (the Simkuliah today page still lists it there). The poller
     now suppresses the state-machine escalation for day-moved items while
     keeping the auto-presence action.
2. **Two app instances on Android**: `launchMode="singleTop"` plus
   `taskAffinity=""` let every notification tap spawn a separate task. The
   launcher activity is now `singleTask` with no affinity override.
3. **Jadwal masuk inconsistency with pengaturan pindah**: the weekly timetable
   derived day/time from meeting dates and from the *first* customization
   found on any meeting — promoting one-off per-meeting moves to the whole
   course and ignoring `custom_day_of_week`. It now loads raw customizations
   and uses only the course-level row (`meeting_id` null): entry day =
   `custom_day_of_week` else majority meeting weekday; entry window =
   absolute override else offset else portal.
4. **Jadwal masuk card layout and dynamics**: the portal reference moved to
   its own line under the entry window ("Portal: Sama" when equal, portal day
   prefixed when the presence day differs); lecturer moved under the course
   meta; courses whose meetings have all finished are hidden (empty state when
   nothing remains). Verified on an emulator with production data via
   mobile-mcp screenshots.
5. **Settings**: the Pindah row renders inline as `[Hari] [16:35] - [18:15]`
   with compact time-only buttons; "Auto-Absen" renamed to "Absen Otomatis"
   everywhere (card, toggles, dialogs, notification toasts, old customization
   dialog), and the auto-absen dialog title is two lines without an em dash.
6. **Matrix detail dialog**: label column narrowed from 120 to 88 logical
   pixels (labels may wrap), values keep the width.
7. **Title Case course names**: new `courseTitleCase` helper (digit tokens and
   internal-cap acronyms survive) applied at every display point; the backend
   `course_label` applies the same casing to push notification titles.

## Verification Matrix

| Target / Stack | Command Executed | Result |
| :--- | :--- | :--- |
| Customization merge semantics | `.venv/bin/pytest tests/test_database_customizations.py` | PASS (rewritten) |
| Day-move suppression + reminder/state machine | `.venv/bin/pytest tests/test_poller_customizations.py tests/test_poller.py` | PASS (2 new tests) |
| Full backend suite | `.venv/bin/pytest -q -m "not slow"` | PASS (174) |
| Weekly timetable: day move, per-meeting isolation, finished filter, title case | `flutter test test/weekly_timetable_test.dart` | PASS (5 new) |
| Full client suite | `flutter test` | PASS (121 + 4 skipped) |
| Automated Pipeline Gate | `python3 scripts/verify_pipeline.py --fast` | PASS |
| Visual (jadwal masuk, pindah row, dialogs) | mobile-mcp on emulator, release APK, production data | PASS |
