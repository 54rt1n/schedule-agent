# Schedule DAV — read-only by default

Schedule DAV serves a single, explicitly named
calendar at `/<calendar>/` and one object per event definition at
`/<calendar>/<name>.ics`. Authenticated OPTIONS and PROPFIND discover the
principal `/@principal/` from `/`, calendar home `/` (paths shown for the default mount), VEVENT collection and
current privileges. Calendar REPORT supports calendar-query and
calendar-multiget. Objects support GET and conditional GET. No TCP listener,
sync tokens, invitations or tasks. Calendar-only mode exposes no address book.
Verify automatic refresh separately from manual synchronization.
See [device verification](DEVICE.md) for the separate device gate.

Use Depth 1 for a collection query with DAV:prop and a VCALENDAR/VEVENT
component filter, optionally with a UTC time-range. Depth 0 addresses only
the collection, not its children. Time matching uses Core's occurrences and
item_agenda. A start-only cutoff probes nearby then the remaining range;
Core expansion failures return 503, never partial success. Other filters,
partial calendar-data projections and timezone overrides are unsupported.
Multiget accepts DAV:prop plus absolute **paths**, not foreign or full URLs.
XML bodies require Content-Length, no compression and at most 64 KiB. CTag
is a digest of sorted member names and ETags, not a change counter. Restoring
the same content restores its tag. Discovery and REPORT use the complete
selected snapshot; no persistent index or additional database is involved.

Set `SCHEDULE_DAV_USERNAME` before starting any listener, for example
`export SCHEDULE_DAV_USERNAME=alex`. Required: 1–254 printable ASCII characters,
no spaces or colon. The login is case-sensitive, does not select a database,
and is independent of the stable principal URL and event organizer.

## Read-only address book (disposable local tests)

For either local transport below, **append** `--contact-id "$ID1" --contact-id "$ID2"`
to serve both collections under the same principal, mount, credential and database
pin. Omit `--calendar` and its argument for address-book only. Omitting all
`--contact-id` options disables CardDAV. Anyone with that account credential
can read both enabled collections; do not add contacts to the demo. No second
route or listener is needed. `contacts` (case insensitive) is reserved when the
book is enabled, and `--disposable-writes` is incompatible with any book.
Use distinct canonical contact UUIDs from the pinned Core schema-5 profile
and matching Core, CLI, MCP and DAV builds. No wildcard.
IDs are visible in process arguments. Selection
is by UUID, not by person: deletion removes the card, but reimporting that UUID
can make it visible again. Stop and restart with a revised list to revoke IDs.
Stopping the listener does not remove copies a client already downloaded.

Follow current-user-principal → addressbook-home-set → `contacts/` under the
configured mount. Use Depth 1 addressbook-query with DAV:prop and an empty
CardDAV filter for all selected contacts, or match FN, UID, TEL or EMAIL by
presence or a single case-folded text-match per property. Use canonical member
paths for addressbook-multiget. GET `<uuid>.vcf` and REPORT return full vCard
3.0 only. Compare CTag then member ETags; no sync-token or change log.
Each collection has independent validators. In combined mode the two home-set
properties return the same path. Only discovery loads both collections;
GET and REPORT read one. A failed collection snapshot can fail shared discovery.

Calendar ATTENDEE addresses are event data, not controlled by the book allowlist.
A roster entry can link a contact privately and record an explicit attendee
address independently. Changing the preferred email does not rewrite an event.
Private contact links do not appear in calendar data. This adapter sends no invitations.

FN is the Core display name, N is empty. Ordered EMAIL and TEL values use
TYPE=PREF for the preferred value and grouped X-ABLabel for free-text labels.
Client support for these labels is unverified. No notes, MyOrg, photos, groups,
structured names, postal addresses or unknown-property round trip. Unsafe
control characters fail the affected read rather than producing a partial list.

## Run on a local Unix socket

Use the workspace environment below. Set `DATA` to an initialized disposable
profile, `PIN` to its independently verified database identity, `TOKEN` to an
owner-only credential file and `SOCKET` to an unused absolute Unix socket path.
Do not put the token in the proxy directory. Both modes require HTTP Basic
credentials (`SCHEDULE_DAV_USERNAME` and the token) and are read-only in these examples.

**Direct TLS (default)**: the socket directory must be owned by the service
user with mode `0700`. Set `CERT` and `KEY` to the certificate chain and key;
clients must verify the hostname and chain. The socket has mode `0600`.

```sh
.venv/bin/python -I -m schedule_dav --data-dir "$DATA" --database-id "$PIN" \
  --calendar primary --credential-file "$TOKEN" --socket "$SOCKET" \
  --certificate "$CERT" --key "$KEY"
```

**Local TLS-terminating proxy only**: use an existing directory owned by the
service user, group set to the intended proxy group, mode **2710** (setgid,
group traverse only). The service binds its own **0660** socket and verifies
group inheritance. The operator must verify group membership, parent traversal,
absence of broader ACLs, and the proxy's public TLS configuration. The group
must be trusted with local plaintext HTTP access. No account names are built in.

```sh
export SCHEDULE_DAV_BASE_PATH=/schedule/dav/
.venv/bin/python -I -m schedule_dav --data-dir "$DATA" --database-id "$PIN" \
  --calendar primary --credential-file "$TOKEN" --socket "$SOCKET" --proxy-unix
```

The environment variable applies in either mode. Unset means `/`; otherwise use
an absolute path with a trailing slash, no empty segments, dot segments, URL
escapes, query or fragment. Forward the prefix **intact** on every request and
in multiget hrefs. For this example, start discovery at `/schedule/dav/`;
the principal is `/schedule/dav/@principal/` and calendar `/schedule/dav/primary/`.
Forwarded headers cannot select a mount or enable plaintext. No TCP listener
is provided. A stale socket is never replaced automatically; verify ownership
and that no process is serving it before administrative cleanup.

## Resource contract

For Core records the default resource name is the record UUID plus `.ics`.
Timed events use the stored iCalendar UID, which need not equal that UUID.
The strong ETag is the quoted SHA-256 digest of the emitted bytes. Items lack
revision times, so their DAV DTSTAMP is the Unix epoch, not a Last-Modified
claim. For resources created through DAV writes, the external UID
and relative name are stored separately from the Core UUID in the same transaction.

The master, EXDATEs and moved overrides share a resource. Cancellation wins
over a retained move. RECURRENCE-ID uses the original series zone, even when
the move uses a different zone. DATE ends are exclusive; point appointments
have no synthetic end. The yearly anniversary and Org repeater projections
use Core's mapping (RFC month-end skipping can differ from Org clamping).
Named-zone definitions are ordered and bounded from the year before the
earliest explicit time through 100 years beyond the latest explicit year,
including UNTIL. Infinite rules remain rules, not expanded lists. A second-fold
instant is encoded as UTC; a recurring start in the second fold fails closed.
Unsupported serialization prevents a partial successful collection listing.

GET and REPORT project Core fields, not an archived ICS upload. Read-only and
primary-write listeners hide Core notes, including on overrides. Only events
created through primary DAV publish Core `description` as VEVENT `DESCRIPTION`;
edits to that field via CLI/MCP are public too. Alarm text and explicit guest
addresses are public; contact links are not. `CLASS` is not access control.
File export and the disposable writer use a different [text mapping](../../docs/scheduling-model.md#calendar-field-visibility).

## Reproduce from the workspace root

Use an isolated environment, Python 3.12 and OpenSSL on PATH:

```sh
uv sync --locked --package schedule-dav --python /usr/bin/python3.12
uv run --locked --package schedule-dav pytest packages/schedule-dav/tests -o junit_family=legacy --junitxml="$TMPDIR/schedule-dav-review.xml"
.venv/bin/python -I -m schedule_dav --help
.venv/bin/python -I packages/schedule-dav/scripts/check_wheels.py
```

Tests create disposable CLI profiles. The stdio MCP subprocess uses upstream
`setup_mcp_server` and the plugin's explicit settings convention, not an
installed Hermes runtime. A trusted test certificate
and connected socket pair exercise the aiohttp application over TLS without a
listening socket. `test_mount.py` additionally starts the CLI on disposable
filesystem Unix sockets (no TCP) and follows returned hrefs under TLS and
proxy mode. JUnit records a redacted database pin and effective timezone.
Each run has a different identity. Never use a real profile for this proof.

The module entry point requires a restricted Unix socket path,
explicit canonical data directory, database pin, calendar and private token
file. It does not infer a profile from the environment, cwd or URL. Confirm the
intended CLI `status` database independently, then use
`schedule_dav.binding.database_id(Path(...))` on that database to obtain the
pin. The pin hashes device and inode; it guards against accidental file swaps,
not malicious changes in place or inode reuse. Reconfirm after restore. Use a
separately generated URL-safe random token (32 random bytes, owner-only file,
Basic username `SCHEDULE_DAV_USERNAME`); replace or remove it to rotate or revoke. Profile
settings load at startup. Use only trusted local configuration directories.

## Engine decision

Xandikos 0.4.11 (`GNU GPLv3 or later` in the distribution metadata) is a fit
for the **read proof**. See workspace LICENSE lines 547–559 for AGPLv3 §13's
GPLv3 combination and corresponding-source terms; retain both licenses and
review source provision before deployment. No Xandikos store is opened.
`webdav.Backend.get_resource` and collection traversal are synchronous; an
explicit async SQLite read transaction builds a request-local view first.
Collection listing builds a complete snapshot, but individual GET and object
PROPFIND query both stores by UUID and serialize only that definition. Only
timezone definitions are cached; no event data survives a request. Core's
normal database factory enables WAL and initialization creates tables, so the
reader uses SQLite `mode=ro` and Core models, query, validation and rendering
functions instead. The primary calendar is implicit as in the CLI; other IDs
must be registered.

Xandikos supplies discovery properties, traversal, XML, multistatus and
multiget. The adapter narrows OPTIONS, privileges, filters and hrefs, uses
Core's recurrence semantics, and escapes carriage returns to prevent XML
newline normalization changing calendar bytes. Do **not** enable the default mutation methods later without
review: in the pinned `xandikos/webdav.py:2557–2585,2630–2723`, DELETE calls a
synchronous `delete_member`, conditional headers are optional, and PUT returns
an ETag even after rewriting. The read snapshot cannot authorize a later write.
The isolated write handler bypasses those mutation methods, not Core.

## Primary calendar writes (opt-in)

Use matching schema-5 Core, CLI, MCP and DAV builds. No older database can
be served. Follow the [offline conversion and restart checks](DEVICE.md#offline-conversion-and-restart) before switching profiles. Back up the
profile and verify its database pin. Run preparation **once**, only if not
already provisioned: it adds identity tables and guards, not another calendar.

```sh
.venv/bin/python -I -m schedule_dav.prepare --prepare-primary "$DATA" --database-id "$PIN"
.venv/bin/python -I -m schedule_dav --data-dir "$DATA" --database-id "$PIN" \
  --calendar primary --credential-file "$TOKEN" --socket "$SOCKET" \
  --proxy-unix --calendar-writes
```

Use only the restricted proxy transport behind authenticated HTTPS or the
direct TLS transport. Forward PUT and DELETE with their conditional headers.
Never combine writes with an address book. Omit `--calendar-writes` and restart
to go read-only without losing resource names. Keep the matching Core installed.

PUT one complete UTF-8 `text/calendar` resource. Create with `If-None-Match: *`
(201); replace or DELETE with one strong `If-Match` from GET (204). GET again
after normalization. Missing conditions return 428; stale ones return 412.
Save the offline edit **before** reconnecting: DAVx⁵ may keep the server copy
without prompting. Compare both versions manually; never retry blindly.

### Primary compatibility matrix

The [synthetic fixtures](tests/schedule_dav_tests/android_fixtures/expected.json)
cite RFC 5545/4791 and pinned DAVx⁵ `synctools` handlers, builders and tests.
**Android-mapped** means a provider field shape, not a phone capture, UI guarantee
or deployment result. **Standards-only** means server interchange; the client
may rewrite or omit it. Names below are fixture stems.

| Area | Android-mapped | Standards-only |
|---|---|---|
| Text and time | `text`: folded Unicode, escapes, location, description, status, class, transparency, sequence; `multiday`: exclusive DATE end | `duration`: DURATION → DTEND, priority (no dedicated Android field) |
| Roster | `local`: suppress Schedule Agent owner/self, retain real guest; `guests`: mailto organizer, CN, roles, responses and RSVP (Android may force true) | — |
| DISPLAY alarms | `relative`: multiple signed start offsets, including after start | `absolute`: UTC and end-relative triggers; Android may convert to start minutes and regenerate text |
| Series | `daily`: all-day skips; `weekly`: zoned DST, BYDAY, UNTIL, skips and move; `yearly`: leap day | `monthly`: BYSETPOS with RDATE and EXDATE; `cancelled`: cancelled timed override → EXDATE |

### Changing an event to or from all-day

PUT to the **same href** with the current ETag and UID. Use `VALUE=DATE`
for both dates (`all_day: true`), not midnight timestamps. DTEND is exclusive;
omit it for one day. To switch back, send DATE-TIME values. A successful
[round trip](tests/schedule_dav_tests/test_event_conversion.py) changes the
ETag, not the event row, UID, creation time or unchanged roster links. Tasks
are separate. Never DELETE and recreate to change the time format.

Send the complete definition, including guests, alarms, description and
location. Keep any existing organizer and RRULE unchanged. An ordinary yearly
meeting can toggle; an anniversary cannot. Existing DATE exclusions, timed
skips, moves or RDATEs block conversion. A protected replacement returns 409
without erasing exceptions. On primary DAV-created events only, a toggle can
preserve hidden master notes; those notes still block other edits and DELETE.
Private notes on moved instances block writes.

### Replacement safeguards

- Use whole-second UTC or unambiguous matching IANA zones (server rules).
  Supply DTEND **or** DURATION; recurring timed durations require `PT…`,
  date durations days/weeks. A timed start alone is a point. Explicit UTC
  `CREATED` is public series metadata (`properties.created`); omitting it on
  replacement preserves the stored value. It is never derived from server
  audit times. UID is immutable. SEQUENCE is
  revision metadata, not a write condition. No invitation delivery.
- DAV-created events allow guest additions and response edits, not
  dropping existing addresses or omitting an existing organizer. Exact saved
  addresses retain private links; private-only rows survive. No contact lookup.
  DELETE requires a DAV-created resource without private links or notes. Imports
  and Org repeaters are protected. Do not add or edit a roster, description
  or recurrence on a server-created event through DAV.
- Send the complete master and exceptions. One DAILY/WEEKLY/MONTHLY/YEARLY
  rule may use INTERVAL, COUNT or UNTIL (not both bounds), WKST and supported
  BYDAY/BYMONTHDAY/BYMONTH/BYSETPOS filters. Timed RDATE requires an RRULE
  and instants, not PERIODs. Include at most 52 skips/moves; all-day series
  support DATE exclusions, not moves. Restore exclusions and moves separately
  from master edits, before changing anchors, inclusions or rules. No series
  collapse, RANGE splits or per-instance guest, description or alarm changes.
  DELETE removes the whole definition. Overlap checks are bounded.
- Missing private/confidential CLASS, nonzero priority, fewer alarms by trigger
  type or lost repeats can cause 409. DISPLAY repeats require positive REPEAT
  and DURATION together. No EMAIL/AUDIO actions, arbitrary extensions or raw
  property storage. On conflict (409) or invalid input (422), inspect the last
  GET before changing the payload. PUT is not a patch: omission can clear
  unprotected fields such as location. Check the complete recurrence set:
  Android may omit RDATE on unbounded rules; omitted skips can restore dates.

## Disposable lab only

**Conflict risk:** DAVx⁵ can resolve a conflict in favor of the server, losing
the phone's offline edit without a prompt. A 412 protects server data, not the
unsent edit. There is no merge or recovery promise. Keep the demo read-only.
Verify the real client's conditional headers, payload and conflict behavior
on separately approved fixtures before any device write trial beyond the lab.

### Fresh local lab

Use matching Core and DAV wheels built from the same revision. Check versions with
`.venv/bin/python -I -c 'from importlib.metadata import version; print([(n,version(n)) for n in ("schedule-core","schedule-dav","icalendar","alembic")])'`.
Use a new private directory under a trusted, canonical scratch parent. Never
point this procedure at an existing profile, installation or demo. `prepare`
initializes Core and DAV tables in the new database; it refuses
even an empty existing destination. On failure leave the partial directory
alone and retry at a new path. The `dav_collection` owner must be `lab`.

```sh
LAB=$(mktemp -d "$TMPDIR/dav-lab.XXXXXXXX") || exit 1
DATA="$LAB/profile"
.venv/bin/python -I -m schedule_dav.prepare --new-disposable "$DATA" --timezone America/Chicago
.venv/bin/python -I -m schedule_cli --data-dir "$DATA" --json doctor
```

Confirm integrity, schema, path, timezone and the `lab` calendar. Set `PIN` to
the printed database-id after independently verifying the database as above.
Use a new private token file plus a disposable certificate/key and a client
that verifies the chain and hostname. Set `TOKEN`, `CERT` and `KEY` to their
absolute paths. Start independently of Hermes in the foreground:

```sh
.venv/bin/python -I -m schedule_dav --data-dir "$DATA" --database-id "$PIN" \
  --calendar lab --credential-file "$TOKEN" --socket "$LAB/lab.sock" \
  --certificate "$CERT" --key "$KEY" --disposable-writes
```

The disposable flag requires direct TLS on the private Unix socket. Omit the flag to reopen read-only, retaining resource names.

PUT a single UTF-8 `text/calendar` resource to a simple relative `.ics` name
under the configured collection. Use `If-None-Match: *` for creation and one
strong `If-Match` from GET for replacement or DELETE. Missing conditions return
428; stale conditions 412. A normalized 201/204 has no validators: GET again.
Never retry a lost response blindly. Compare the current resource first.

### Supported replacement contract

- Use canonical iCalendar fields, whole-second UTC or matching unambiguous
  IANA local times. Do not supply custom VTIMEZONEs; only an exact echo from
  the current resource is accepted. Notes use DESCRIPTION. Omitted private
  X-SCHEDULE-DESCRIPTION survives. Omitted standard location or notes mean
  removal. UID is immutable; the server owns DTSTAMP, PRODID and incarnation.
- DATE uses exclusive DTEND. A date without an end is one day; an anniversary
  needs `X-SCHEDULE-KIND:anniversary` and no end. A timed start without an
  end is a point. These three kinds only support whole-definition changes.
- Timed series accept `FREQ=DAILY;COUNT=n` or `FREQ=WEEKLY;COUNT=n` with 1–52
  occurrences. Send the complete series, one master plus EXDATEs for skips
  and matching-UID VEVENTs with RECURRENCE-ID for moves. DELETE removes the
  **entire series**. To restore an occurrence send an otherwise unchanged
  master omitting that exception. Combining removal of exception identities
  with master edits is rejected. Review the whole set before PUT. Change
  anchors or rules only after restoring exceptions. Core can conservatively
  reject otherwise valid swaps if an intermediate slot is occupied.
- No Org repeaters, unbounded rules, RANGE/future splits, arbitrary extensions,
  attendee edits, alarms, imported targets, anniversary changes or bulk delete. An
  unsupported reminder results in rejection, not reminder synchronization.

### Backup, stop and recovery

Disable client sync first, save any unsent edits separately, stop DAV (SIGINT)
and quiesce the other writers. Revoke the lab token by removing its private
file. Before experiments create and inspect a backup; after a failure restore
the known-good backup only to an unused directory, never over the original:

```sh
.venv/bin/python -I -m schedule_cli --data-dir "$DATA" backup create "$LAB/before"
.venv/bin/python -I -m schedule_cli --data-dir "$DATA" backup inspect "$LAB/before"
test ! -e "$LAB/recovery" && test ! -L "$LAB/recovery" || exit 1
.venv/bin/python -I -m schedule_cli --data-dir "$LAB/recovery" backup restore "$LAB/before" --apply
.venv/bin/python -I -m schedule_cli --data-dir "$LAB/recovery" --json doctor
```

Compare UUIDs, series exceptions, timezone and resource bytes/validators in the
same projection with a new database pin and new token. Read-only mode hides
lab notes, so its bytes and validators can differ. Reconcile pending
edits manually before any reconnect. If separately authorized later, select
only the dedicated DAVx⁵ test account and `lab` calendar; never reuse the demo
account. No device, network or production cutover follows from local tests.