# Schedule Core contact policy

One contact UUID identifies one person. No matching, merging or deduplication by name, phone or email. Imports update only by explicit UUID; unknown UUIDs are retained, absent ones allocated. Reject repeated IDs in a batch. Preserve omitted fields on updates.

**Shared addresses.** Retain EmailStr normalization and exact SQLite uniqueness (not case-folding the local part). Enforce across preferred and secondary slots. A shared mailbox cannot belong to two contacts yet; reject the conflicting write, never reassign it. Phones may be shared; retain entered formatting. Search all email values by case-insensitive substring, never labels.

**Representation.** `emails` and `phones` are ordered arrays of `{value, label, preferred}`. A label is optional free text. At most one true preference per list; default to the first entry, return preferred first. No repeated values within a list. Scalar `email` and `phone` are the preferred slots themselves. Store their labels and only non-preferred entries alongside those existing columns. No second contact or independent copy. A scalar edit retains the label and secondaries; null removes just the preferred entry, promoting the next entry. To promote an existing secondary explicitly, submit the full list. A supplied list replaces that kind only; `[]` clears it. If both forms are supplied they must agree. JSON and CSV preserve both arrays (JSON cells in CSV); old scalar files remain accepted.

**Other fields.** Keep display name and private free-form notes, not structured name guesses. Defer given/family names, organizations, postal addresses (may be shared), dates, photos, groups and extension properties until explicit mapping and retention policies exist. Future unmapped properties belong on the same UUID, never a shadow editable card. Do not import unsupported fields silently. Never expose notes or MyOrg relationship documents by default. The disposable CardDAV binding is read-only and limited to selected contacts.

**Timed event roster.** `participants` is a replacement array. CLI and MCP accept
`{"contact":"Alex Smith"}` or `{"contact":"alex@example.org"}` instead of passing a
UUID. The lookup must match one person in this profile and stores only the ID.
An explicit `attendee` is independent of this private lookup. For example, `[{"contact_id":"CONTACT-UUID","attendee":{"address":"mailto:alex@example.org","partstat":"ACCEPTED"}}]` links an explicit guest snapshot to a contact in this profile. Substitute the actual UUID. A phone-only contact can participate with just `contact_id`; an external guest needs only `attendee`. Neither name nor address establishes a link. A change of contact preference never rewrites the saved mailbox or response. The organizer is a separate public address object.

To unlink, retain `attendee` but omit `contact_id`; to remove the public guest but retain private membership, do the reverse. Keep all other rows in the replacement. `[]` removes everyone. Unlink before deleting a contact. Private links are not exported or inferred on import. Public RPC edits cannot assign private links or replace linked rosters. No invitation delivery is implied.

**Storage.** `init` creates a fresh schema-3 SQLite profile. Use matching builds; incompatible stores are refused, not upgraded by CLI, MCP or API startup. Profile `user_version` is independent of the public JSON envelope version.

## Disposable example

```bash
LAB=$(mktemp -d "$TMPDIR/contacts.XXXXXXXX") || exit 1
run() { .venv/bin/python -I -m schedule_cli --data-dir "$LAB/profile" --json "$@"; }
run init
run contacts create --name Alex \
  --emails '[{"label":"work","value":"work@example.org","preferred":true},{"label":"home","value":"home@example.org"}]' \
  --phones '[{"label":"mobile","value":"00123"},{"label":"desk","value":"456"}]'
run contacts list --email home@
run contacts update "$CONTACT_ID" --phone 789   # set CONTACT_ID to the emitted UUID first
run contacts export --format csv --output "$LAB/contacts.csv"
run contacts import "$LAB/contacts.csv" --format csv  # validation preview, not a conflict check
```

CLI `--data` and MCP `create_contact` accept the same object. MCP `update_contact` takes `{id, patch}`. On import, omit a field entirely to preserve it. Empty scalar CSV cells mean null, not omission; a full export carries both scalar and collection forms, so change both consistently or remove the redundant scalar column. Use JSON to distinguish empty notes from null. File interchange preserves UUIDs but does not restore historical timestamps; use a database backup for exact recovery. Exported notes are private data.
