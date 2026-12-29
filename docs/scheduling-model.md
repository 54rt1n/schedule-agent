# Schedule Agent: people, events and invitations

Each event has one roster. Each entry can link a contact, record a guest address, or do both. See the [contact policy](contact-model.md) for channel storage and the [DAV runbook](../packages/schedule-dav/README.md) for calendar and address book access.

Suppose Alex accepted a meeting at a work address and later changed jobs. We want to answer both **“Which meetings involved Alex?”** and **“Which address accepted this meeting?”** The first answer needs a stable contact reference. The second needs the address and response recorded on this event. One participation can hold both facts. Looking up today's preferred email cannot recover either fact reliably.

## Design for one current version

Core, CLI, MCP and DAV require SQLite schema 5. There is no legacy reader or automatic migration. See [offline conversion and restart](../packages/schedule-dav/DEVICE.md#offline-conversion-and-restart).

One `Event` row holds a timed interval, point, all-day range or anniversary. With `all_day` true, `start_date` and optional exclusive `end_date` store calendar dates, not midnight instants. Otherwise the row stores timestamps. No end means one day for a date or a point for a timestamp. Tasks alone use `schedule_item`; toggling a date never creates a task.

An [all-day toggle](cli.md#event-dates-and-times) updates the same row. Its ID, UID, creation time and DAV href stay fixed; the revision and ETag change. The [annual round-trip test](../packages/schedule-dav/tests/schedule_dav_tests/test_event_conversion.py) also checks unchanged participant IDs, private links, notes and public fields. It rejects conversion with an existing date exclusion rather than guessing a replacement instant.

## One model, different views

```text
Owner commands (CLI, MCP)       Other supported writers and imports
             \                    /  validate authority and intent
              Schedule Core  ───────── one profile database
                │       │
                │       └── Contact ── selected fields ── vCard / CardDAV
                └── Event ── organizer and public attendees ── iCalendar / CalDAV
                         └── authorized scheduling action ── iTIP (future)
```

Core owns identity, validation, recurrence, edits and transactions. Each adapter translates a request into a Core operation and returns only fields appropriate to its audience. A DAV collection is a view, not an independent store. Serving both collections under one account does not make a calendar reader entitled to every address-book entry.

### Calendar field visibility

“Public” means visible to an authenticated calendar reader. `CLASS:PRIVATE` and `CONFIDENTIAL` are metadata, not redaction rules.

| Core data | Read-only and primary-write DAV | Trusted owner view |
|---|---|---|
| Title, time, location, recurrence, `properties` | Includes status, transparency, class, priority and DISPLAY alarms **including alarm text** | CLI/MCP definitions expose structured fields, not raw ICS |
| `description` | VEVENT `DESCRIPTION` only for primary DAV-created records, even after owner edits | Separate field; ICS file export uses `X-SCHEDULE-DESCRIPTION` |
| `notes` including moved-instance notes | Hidden; protected against primary writes | ICS file export can include them as `DESCRIPTION`; never share an unchecked export |
| Organizer and attendees | Explicit mailboxes and supported parameters, not local owner/self labels, contact IDs or private-only rows | Roster retains private associations |

The disposable lab writer uses the file text mapping, not the primary privacy policy. Primary DAV rejects incoming `X-SCHEDULE-DESCRIPTION`. On replacement it preserves private-only rows and links by exact guest address, rejecting guest loss or organizer omission. Owner roster replacement is a separate, trusted action. See the [matrix and limits](../packages/schedule-dav/README.md#primary-compatibility-matrix).

### Logical schema

Names below describe data, not literal Python signatures, SQL columns or JSON keys. Cardinalities apply to the initial event model; a scheduling message has additional method-specific requirements.

| Owner | Field and cardinality | Meaning and visibility |
|---|---|---|
| Contact | Profile UUID × 1; display name; emails and phones × 0..n | Current person and labeled channels. Preferred values are defaults for a new selection, not live pointers from old meetings. Contact notes stay private. |
| Event definition | Internal ID × 1; calendar UID × 1; time, optional recurrence and exceptions | Core identifies the record. Calendar clients identify the series by `UID` and a particular override by its original `RECURRENCE-ID`. A moved start is not a new occurrence key. |
| Event definition | Organizer × 0..1 | Calendar address and optional public name. The organizer is not automatically an attendee, and an imported organizer value grants no authority. |
| Event definition | Participations × 0..n | The one authoritative roster. A solo event has no rows. Do not maintain parallel editable arrays of people and recipient strings. |
| Participation | Local contact reference × 0..1 | Explicit, profile-scoped and private. Never infer it from a name, email, phone, `CN` or directory URL. |
| Participation | Attendee details × 0..1 | If present: one calendar address plus optional public name (`CN`), role (`ROLE`), participation status (`PARTSTAT`) and response request (`RSVP`). Keep the parameters with the address they describe. |
| Event revision | `SEQUENCE`, `DTSTAMP` | Scheduling revision and timestamp, not an HTTP ETag, database version or proof of delivery. Preserve supplied values when supported. |

**Invariant:** every participation has a contact reference, attendee details, or both. The organizer is separate. A contact may appear across many events. An event need not refer to any contact.

| Local reference | Attendee address | Example | Calendar output |
|---|---|---|---|
| Yes | Yes | Alex, invited at the selected work address | One `ATTENDEE` with that address and its parameters; no contact ID |
| No | Yes | External guest not in the address book | One `ATTENDEE`; no contact created |
| Yes | No | Private association with a phone-only contact | Nothing about this person |
| No | No | Not a meaningful participation | Reject the empty row; use an empty roster for a solo event |

## How the standards map to Core

**The RFCs describe interchange.** The private reference, disclosure policy and migration rules are Schedule Agent decisions. No client needs to understand our database to read a meeting.

- **Event and roster.** [RFC 5545 §3.6.1](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.6.1) defines `VEVENT`. [§3.8.4](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.8.4) distinguishes `ATTENDEE`, `CONTACT`, `ORGANIZER`, `RECURRENCE-ID` and `UID`. `CONTACT` is published contact information, not our foreign key. `DIR` is a directory reference, not permission to resolve or disclose a local card. A [calendar address](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.3.3) is a URI; the examples use `mailto:`. Don't blindly prepend `mailto:` to arbitrary identifiers.
- **Response semantics.** Under [RFC 5545 §3.2](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.2), `ROLE` describes expected involvement; `RSVP=TRUE` asks for a response; `PARTSTAT=ACCEPTED` records a participation state. None proves that a message was delivered. `ROLE=NON-PARTICIPANT` still exposes an attendee address and is not a private link. See also [§3.8.7](https://www.rfc-editor.org/rfc/rfc5545.html#section-3.8.7) for revision fields.
- **Rich participant descriptions.** [RFC 9073 §§7.1–7.1.1](https://www.rfc-editor.org/rfc/rfc9073.html#section-7.1) allows public `PARTICIPANT` components with their own `UID` and `PARTICIPANT-TYPE`. A component is schedulable when its `CALENDAR-ADDRESS` matches an `ATTENDEE`. Keep scheduling parameters on `ATTENDEE` for interoperability. `STRUCTURED-DATA` can reference a vCard, but **do not emit a private association as a `PARTICIPANT`, a card URL or an extension property**. Publishing rich components is not required for the initial model.
- **Contact representation.** Our selected-card view uses vCard 3.0 ([RFC 2426 §3.3](https://www.rfc-editor.org/rfc/rfc2426.html#section-3.3)), including `TYPE=PREF`. The selected card's `UID` is the Core contact UUID. It does not become the event UID. vCard 4.0 has a distinct [numeric preference parameter](https://www.rfc-editor.org/rfc/rfc6350.html#section-5.3) and a [calendar address property](https://www.rfc-editor.org/rfc/rfc6350.html#section-6.9.2); do not assume every `EMAIL` is a scheduling endpoint or silently mix versions.
- **Resource access.** [CalDAV, RFC 4791 §4.1](https://www.rfc-editor.org/rfc/rfc4791.html#section-4.1) and [CardDAV, RFC 6352 §5](https://www.rfc-editor.org/rfc/rfc6352.html#section-5) describe collections of calendar objects and cards. A DAV href locates a resource; its ETag validates a representation. Neither identifies a person. A calendar attendee may already be visible even when their card is not selected for sync.

## Worked example: one meeting, three relationships

Alex is a known guest who accepted. Lee is an external, optional guest who has not answered. Pat is a private, phone-only association. The organizer is a separate calendar user. Below is the **intended public calendar resource**, not a scheduling message. Continuation lines begin with a space; use CRLF when transmitting iCalendar.

```ics
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Schedule Agent//Model Example//EN
BEGIN:VEVENT
UID:design-review-42@example.org
DTSTAMP:20270105T150000Z
DTSTART:20270112T160000Z
DTEND:20270112T163000Z
SEQUENCE:2
SUMMARY:Design review
ORGANIZER;CN=Sam:mailto:sam@example.org
ATTENDEE;CN=Alex;ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED:
 mailto:alex@work.example.org
ATTENDEE;CN=Lee;ROLE=OPT-PARTICIPANT;PARTSTAT=NEEDS-ACTION;
 RSVP=TRUE:mailto:lee@example.org
END:VEVENT
END:VCALENDAR
```

A reader can recover both guests and their distinct states. They cannot tell which guest is in the owner's address book or that Pat is associated. This loss is intentional: an `.ics` export is **not** a private backup. A local edit to Pat's link alone should leave these bytes and their DAV validators unchanged.

### Edits and history

1. **Select:** a trusted command can explicitly choose Alex and a particular calendar address. Save both together. A literal address from an import stays unlinked, even if it matches Alex. Never interpret an external `contact:<uuid>` as a lookup command.
2. **Edit:** changing Alex's preferred address affects future choices, not this address, name snapshot or reply. Changing the recipient is a new scheduling decision; do not transfer an acceptance to another address. Omitting the roster in a title patch means preserve it.
3. **Unlink versus remove:** unlinking Alex leaves the guest intact. Removing the guest can retain the private link. Removing the final fact removes the row. A client that sees only public data cannot clear hidden links by omission.
4. **Recur and reconcile:** start with links on the event definition. Preserve them through moves, skips and restores. Reject unsupported occurrence-specific roster changes rather than silently applying them to the series. Verify source ownership before replacing an imported definition; matching text or an address is insufficient.
5. **Migrate:** retain old identifiers without manufacturing contact links, RSVP decisions or proof of invitation. A lossy legacy roster replacement must fail explicitly. Decide linked-contact deletion, ID reuse and ambiguous replacements before enabling destructive writes. Never attach old history to a newly created person by address reuse.

## From a saved meeting to an invitation

Saving or importing this example in Schedule Agent does not send anything. **Delivery is a separate capability.** [iTIP, RFC 5546 §3.2](https://www.rfc-editor.org/rfc/rfc5546.html#section-3.2) defines event transactions. A future implementation must distinguish:

| Action | Message | Check before changing state |
|---|---|---|
| Invite or reschedule | Organizer → `REQUEST` | Authorize the organizer and recipients; retain UID and use the appropriate revision for a reschedule. |
| Respond | Attendee → `REPLY` | Verify the sender, event, occurrence and revision. Apply only that attendee's response; handle stale and duplicate replies. |
| Cancel | Organizer → `CANCEL` | Verify authority and whether the cancellation covers an occurrence or the series. Local unlinking is not cancellation. |

[CalDAV Scheduling, RFC 6638 §3](https://www.rfc-editor.org/rfc/rfc6638.html#section-3) can trigger scheduling as a consequence of writes. Do not enable it as an incidental side effect of adding `PUT`. Define authorization, delivery failures and external transport separately. The combined read-only account is not an invitation service.

## Core contracts and tests

The [Core roster](../packages/schedule-core/src/schedule_core/participation.py) implements `Roster`, `Participation`, `Address` and `Attendee` as trusted values. `to_event` builds only a fresh component's identity and participation fields. It is **not** a complete event serializer. `from_event` reads that public subset and returns unlinked guests. Never use it to replace the stored event or expose trusted model JSON as a public response.

The [contract tests](../tests/unit/core/test_participation.py) exercise simple ASCII `mailto:` addresses, optional organizer, independent attendee responses, private links and solo events. The [roster integration test](../packages/schedule-dav/tests/schedule_dav_tests/test_roster.py) creates a timed event through MCP, reloads it in a new CLI process, changes the contact address and event title, then compares file export with the DAV resource. It tests recorded responses, not receipt of real replies. Public reimport creates unlinked guests and refuses replacement of privately linked events.

## Storage and interfaces

[Event and Participant](../packages/schedule-core/src/schedule_core/db/models/event.py) store organizer, UID, sequence and stamp on the event and ordered rows with optional contact ID and attendee JSON. [Core](../packages/schedule-core/src/schedule_core/calendar_service.py) validates links and distinguishes public edits from private link changes.

Omit `participants` on update to preserve the roster. An explicit list replaces it, and `[]` clears it. Filter event definitions with `--participant contact:<uuid>` to find meetings associated with a person even after an address changes.

[File import](../packages/schedule-core/src/schedule_core/interchange.py), [Core export](../packages/schedule-core/src/schedule_core/exporting.py) and the [iCalendar exporter](../packages/schedule-core/src/schedule_core/event/exporters/ical_exporter.py) handle calendar interchange. The DAV [calendar codec](../packages/schedule-dav/src/schedule_dav/codec.py) and [card encoder](../packages/schedule-dav/src/schedule_dav/cards.py) expose different views under one account. See the [combined-account test](../packages/schedule-dav/tests/schedule_dav_tests/test_dual.py).

Per-occurrence guest overrides and invitation delivery are not supported.
