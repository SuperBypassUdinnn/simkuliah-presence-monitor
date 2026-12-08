# F-042 — Cold-Start-Safe Device Registration

- **Status**: In Progress
- **Date**: 2026-12-08
- **Parent Plan**: `.planning/01-architecture-mvp.md`
- **Issues**: follow-up to the FCM activation diagnosis (owner chat)

## Summary

Device registration used to fire once per app start with a 10-second
timeout. On the Render free tier the backend cold-starts in 30-60 seconds
while holding the incoming request, so the first app-open after a spin-down
lost the race and registration failed silently. `device_tokens.last_seen`
had gone stale (Nov 27) even though the owner had installed newer builds.

`DeviceService.registerDeviceToken` now performs up to three attempts with a
60-second per-attempt timeout and a short backoff, tolerating the cold start;
5xx responses are retried while 4xx fails fast (permanent for the token).
`unregisterDeviceToken` inherits the cold-start-safe timeout (single
best-effort attempt). Timeouts/backoff/attempts are constructor-injectable
for tests.

## Verification Matrix

| Target / Stack | Command Executed | Result |
| :--- | :--- | :--- |
| Registration retry semantics | `flutter test test/device_service_test.dart` | PASS (7 tests, 3 new: 5xx retries, connection-error retry then success, 4xx fail-fast) |
| Full client suite | `flutter test` | PASS (123 + 4 skipped) |
| Live E2E against production | `dart run tool/live_register_check.dart` with the real device token | `register ok=true` in 1.5 s; Supabase `last_seen` advanced 02:50 -> 03:45 |
| Automated Pipeline Gate | `python3 scripts/verify_pipeline.py --fast` | PASS |

## Follow-ups

- `submitActionToken` (notification action buttons) still uses a 15-second
  timeout without retries; a cold start during a tap would fail the action.
  Deliberately left out of this change: actions are time-sensitive and
  double-submit semantics need care.
