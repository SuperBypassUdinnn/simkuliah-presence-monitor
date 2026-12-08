# simkuliah-presence-monitor Architecture & System Design

## 1. Overview
High-level system topology, domain boundaries, and data flow specifications.

- **Mode**: `monorepo`
- **Active Stacks**: `python` (FastAPI backend), `flutter` (Android + desktop client)
- **Database Architecture**: `postgres` (Supabase: Postgres, PostgREST, Realtime, FCM token registry)
- **Infrastructure**: backend on Render (no containers in-repo); release APKs built locally only (private env)

## 2. High-Level Component Topology

```text
[ Flutter Client (Android / Linux desktop) ]
        │  Supabase client (read + write)         │  HTTP
        ▼                                         ▼
[ Supabase Postgres + Realtime ]◄──────[ FastAPI Gateway (Render) ]
        ▲                                         │
        │ upserts / state writes                  │ scrape + confirm
        └────────────[ AdaptivePoller ]◄──────────┘
                        │                          [ Simkuliah Portal ]
                        ▼
            [ ntfy + FCM notification dispatch ]
```

Data flow rules:

- **Client reads Supabase directly** (`schedules`, `meetings`,
  `local_overrides`, `schedule_customizations`, `user_preferences`) via
  PostgREST and subscribes to Realtime for today's meetings. The backend owns
  the write path for poller-derived state; the client owns user-authored
  writes (overrides, customizations, preferences, device tokens).
- **The backend gateway is the only process that talks to Simkuliah.** The
  `AdaptivePoller` logs in, scrapes the today page and dashboard, upserts
  schedules/meetings into Supabase, evaluates the notification state machine,
  and dispatches through `MultiDispatcher`: FCM is the primary mobile transport once its credentials
   are configured, with ntfy serving only as the bootstrap fallback while
   they are absent. The client's
  interactive confirmation goes through `POST /api/v1/presence/confirm`
  (same confirmer, same invariants).

## 3. Cross-Cutting Invariants

1. **Unified Response Envelope**:
   ```json
   {
     "code": 200,
     "message": "Operation completed successfully",
     "data": {}
   }
   ```
2. **Standardized Error Envelope**:
   ```json
   {
     "code": "ERR_INVALID_INPUT",
     "message": "Localized human-readable error description"
   }
   ```
3. **Strict Domain Layer Separation**:
   - Entities and domain logic do not depend on external frameworks.
   - Adapters handle transport-specific protocols (HTTP, gRPC, CLI).

## 4. Domain Semantics (binding for both stacks)

- **Effective vs portal time**: every scheduling/display surface shows the
  customized lecture window (absolute override > relative offset > portal
  window), with the portal window as a secondary hint when it differs.
  Resolution order must stay identical in the backend
  (`compute_effective_lecture_times`) and the client.
- **Customization scope**: course-level rows (`meeting_id` NULL) move or
  re-time a whole course; per-meeting rows carry per-meeting toggles.
  Resolution is a field-wise merge — the meeting row overlays only the fields
  it sets; it never replaces the course row wholesale.
- **Notification lifecycle**: single monotonic state machine
  (`state_machine.py`), ranks persisted in `notification_logs` so backend
  restarts never re-push. Day-moved courses (`custom_day_of_week`) are
  suppressed on the original portal weekday; the auto-presence action remains
  active. Times are naive WIB (`app.core.time_zone`).
- **Private env boundary**: Simkuliah NPM/password and FCM credentials live in
  uncommitted `.env` files (dart-define for the client, backend env on
  Render). GitHub CI runs lint/test/contract verification only and must never
  build or publish release APKs.

## 5. Release model

The git tag `v<version>` is the authoritative release marker; the version
mirrors in `client/pubspec.yaml` (single source for the Android versionCode /
versionName). There is no root `VERSION` file. Release APKs are built and
attached locally, never from CI.
