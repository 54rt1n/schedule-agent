# Calendar verification and restart

Server tests are not a rollout or physical Android signoff. Use isolated data
and credentials. Do not change a live profile or service without approval.

## Offline primary checks

From the workspace root run the [DAV suite](README.md#reproduce-from-the-workspace-root),
including [primary writes](tests/schedule_dav_tests/test_primary.py) and
[Android cases](tests/schedule_dav_tests/test_android_events.py), [fixture replay](tests/schedule_dav_tests/test_android_corpus.py)
and [event toggles](tests/schedule_dav_tests/test_event_conversion.py). Use a
fresh schema-5 profile (`schedule --data-dir "$DATA" init --timezone America/Chicago`),
not the narrower `lab` writer. Follow [primary setup](README.md#primary-calendar-writes-opt-in).

1. Authenticate and PUT each [fixture](tests/schedule_dav_tests/android_fixtures/expected.json)
   under its own primary href with `If-None-Match: *`. Compare normalized GET,
   multiget, CLI definitions, bounded occurrences and MCP against the listed
   semantics, not original line order. Check hidden notes and private links
   with synthetic markers; neither belongs in GET or REPORT.
2. Edit with a fresh GET ETag, then replay the old PUT and DELETE (412).
   Confirm unchanged server bytes, validators and Core values after rejection.
   Edit via CLI/MCP, restart DAV on the same profile and compare href, UID,
   Core ID, exceptions, bytes and validators before and after restart.

## Offline conversion and restart

Only SQLite schema 5 is supported. Skip conversion for current profiles.
The application has no legacy migration path. The external, standalone
`v4_to_v5.py` accepts only a closed schema-4 database and a new output file.

1. Disable sync, save unsent changes separately, stop DAV and quiesce all
   writers including MCP. Keep the original profile and a verified private
   backup untouched. Work in a private directory with a checkpointed backup
   copy named `input.db`. Neither path may have WAL, SHM or journal sidecars.
   Do not discard sidecars to force conversion.
2. Review the external script (not shipped). With the schema-5 environment's
   Python, pass **two database filenames**, not profile directories:

   ```sh
   python -I v4_to_v5.py input.db new.db
   ```

   The converter reads the source without modifying it, creates `new.db`
   exclusively, consolidates events and checks integrity, links and readiness.
   It does **not** copy configuration. Stop if unavailable or validation fails.
3. In a new private profile, place the output as `schedule-agent.db` alongside
   a separate copy of the original `config.json`. Run `schedule --data-dir "$DATA" --json doctor`
   with `DATA` pointing there. Verify schema 5, timezone, dates, IDs, separate
   tasks, rosters, exceptions and DAV mappings before switching profiles.
   Recompute the [database pin](README.md#reproduce-from-the-workspace-root)
   for the final file. Do not re-provision existing primary mappings. Point
   matching CLI, MCP and DAV builds at the same profile. Restart MCP and start
   DAV without write flags. Verify discovery and reads, then repeat the write
   checks on a disposable copy before enabling sync. On failure keep
   sync off; revert profile, builds and pin together, reconciling edits first.

## Physical primary write verification

Use the reachability and identity checks below, then separately authorize
`--calendar-writes` for a disposable **primary** account. Refresh the calendar
list and sync. Create, move and delete a plain test appointment, checking
CLI/MCP after each sync. Toggle a yearly test meeting without exceptions to
all-day and back. Verify exclusive ends, unchanged href/UID/ID, new ETag,
guests, alarms and no duplicate or exposed notes after each sync.
Repeat the [Android-mapped cases](README.md#primary-compatibility-matrix)
the app exposes, using synthetic guests only. Compare both directions after
a second sync and restart. Record client versions, unsupported UI fields,
alarm changes, occurrence counts and any lost data. Do not infer delivery.

For a conflict, save a copy of an offline edit, change the same test event
server-side, then reconnect. Record conditional headers (redacted), status,
server result and whether the phone discards its edit. A 412 protects only
the server. Stop on divergence; never clear app data or force a retry.

## Read-only device verification

The server listens on a Unix socket. Use a trusted HTTPS proxy for device
access and keep the account read-only. `--disposable-writes` requires direct
TLS and must not run through the proxy. Use a separate test profile and account;
agree on the network route, certificate owner, test window and teardown first.

1. **Resolve reachability and trust first.** Agree on a private hostname and
   route, firewall scope and DNS. Separately qualify the TLS endpoint and every
   proxy hop with disposable data before phone use. For local TLS termination,
   follow the restricted socket requirements in README.md. Preserve the full
   configured mount (for example `/schedule/dav/`), DAV methods,
   Depth, Authorization and XML. Verify the phone trusts the full certificate
   chain and hostname; never bypass TLS checks. The socket-pair test certificate
   is not a deployment certificate. Disable credential/body logging throughout.
2. **Confirm identity.** Pin one disposable CLI data directory, database ID,
   timezone and calendar. Use a dedicated revocable token, not Hermes credentials.
   Verify the intended installed CLI/MCP profile independently before claiming
   installed integration. Seed an ordinary event, a date-only event, a point,
   a DST-crossing old weekly series with a skip and moved instances inside and
   outside the cutoff, plus a separate hidden calendar. Check CLI results first.
3. **Discover.** Record Android, F-Droid DAVx⁵ and calendar app versions. Use
   the approved HTTPS base URL including the mount, the configured `SCHEDULE_DAV_USERNAME` and the test
   token. Enable only the selected read-only calendar. Verify no tasks, other
   calendars or unrelated accounts appear or change. Confirm OPTIONS/PROPFIND
   and query/multiget behavior from redacted status and method evidence.
4. **Compare.** Sync twice unchanged. Check titles, wall times, exclusive dates,
   original vs moved instances, no duplicates and no writable permission. Enable
   the past-event cutoff. Confirm the old master still contributes future events.
   Apply server-side create/edit/delete via isolated CLI/MCP and manually sync
   after each. Then make a new server-only edit, **do not manually sync**, and
   wait for an automatic cycle. Record before/after CTag, cycle timing, results
   and any battery/background restrictions. A manual retry is not a background pass.
5. **Stop and recover.** On incomplete listings, misplaced data, errors or any
   write capability, disable sync first. Revoke the credential, stop the test
   endpoint and remove the private route and disposable account. Keep only redacted results.
