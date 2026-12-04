# Coding Standards — simkuliah-presence-monitor

Canonical judgement calls for the `code-review` **Standards** axis. Mechanical
style is delegated to the linters and formatters in `scripts/verify_pipeline.py`
(`ruff` for Python, `flutter analyze` + `dart format` for Dart) and is never
duplicated here. Anything not listed defaults to the Fowler smell baseline plus
the Karpathy invariants in `AGENTS.md`.

## Domain semantics (never regress these)

1. **Effective time wins, portal time is the reference.** Any display or
   scheduling surface shows the customized lecture window (absolute override >
   relative offset > portal window) and, when it differs, also shows the
   portal window as a secondary hint. The backend mirror is
   `compute_effective_lecture_times`; the client mirrors live in
   `weekly_timetable.dart` and `meeting_grid_tile.dart`. Keep the resolution
   order identical on both sides.
2. **Customization scope is two-tier.** Course-level rows (`meeting_id` NULL)
   may move or re-time a whole course; per-meeting rows carry only per-meeting
   toggles (auto-absen) unless they explicitly set a field. Resolution must be
   a field-wise merge (course row as base, meeting row overlaying fields it
   actually sets) — never return the meeting row verbatim. Backend
   (`resolve_effective_customization`) and client
   (`_resolveEffectiveCustomization`) must agree.
3. **Notification state is monotonic and restart-safe.** The state machine
   never regresses below the last dispatched level; dispatched ranks persist in
   `notification_logs`. New notification paths must respect both guards before
   dispatching.
4. **Day moves suppress, never synthesize.** A course moved via
   `custom_day_of_week` gets no notifications on its original portal weekday.
   The auto-presence *action* stays active because it only fires when a live
   card is genuinely open. Do not add portal-day notification paths for
   day-moved courses.
5. **WIB everywhere.** The backend stores and compares times as naive WIB
   (`app.core.time_zone`), never host-local time — Render containers run UTC.
   New backend time handling goes through `naive_wib_now` / `as_wib`.

## Flutter client conventions

6. **Models stay raw, views transform.** `MeetingModel` / `ScheduleModel` keep
   the values Simkuliah publishes; display-case transforms (e.g.
   `courseTitleCase`) happen at render points only. Do not mutate models to
   change presentation.
7. **Loading discipline goes through `LoadEpochGuard`.** Any view that fetches
   uses the epoch guard so late-settling futures cannot corrupt state, and
   refreshes via `RefreshBus` subscription with silent refetch when cached data
   exists. A new view without the guard is a blocking finding.
8. **Resilience wrapper for network calls.** Service methods use
   `_runWithResilience` (hard deadline + single fast retry) rather than raw
   awaits; user-facing failures map through `friendlyErrorMessage`, never raw
   exception text.
9. **Indonesian UI copy, technical English artifacts.** User-visible strings
   are Indonesian and consistent across surfaces (e.g. "Absen Otomatis", not
   "Auto-Absen"); repository artifacts, comments, and commit messages follow
   the language policy in `AGENTS.md`.
10. **Dialogs cap their content height** (~65% of viewport) so short content
    renders compact and centered; long content scrolls internally.

## Backend conventions

11. **Repository is the only Supabase boundary.** Routes and services talk to
    `DatabaseRepository`; no route builds its own `.table(...)` queries.
    Database calls run through `_with_retry`.
12. **External identity stays out of the repo.** Simkuliah NPM/password, FCM
    credentials, and API tokens come from environment only. Never commit
    `client/.env`, `backend/.env`, service-account JSON, or any `sbp_` /
    `sb_secret_` value; `.env.example` files document shape, not values.
13. **Poller degradation is non-fatal.** A failure in one meeting's status
    fetch, override lookup, or notification log write logs a warning and lets
    the tick continue; only session/login and schedule-fetch failures back off.
14. **Android release builds run locally only.** The release APK embeds the
    private dart-define env (Simkuliah NPM/password); GitHub CI must never
    build or publish release APKs. CI is limited to lint, test, and contract
    verification. See the constraint in `AGENTS.md`.

## Naming and structure

15. **Non-trivial files carry architecture headers** (`Purpose`,
    `Data & Logic Flow`, `Key Components`) and keep two blank lines between
    major members — this is a repo rule, not a linter rule.
16. **Feature work lands with an F-XXX log** in `docs/backlog/features/` and,
    when it introduces a structural decision, an entry in `.planning/`.
17. **Status strings mirror Simkuliah values** (`hadir`, `tidak_hadir`,
    `pending`, override types) in lowercase at model boundaries; display
    casing happens in presentation code.
