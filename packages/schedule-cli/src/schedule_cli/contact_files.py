"""Contact file representation. All values are validated by Core, including legacy rows."""

import csv
import io
import json
from pathlib import Path

from schedule_core.contracts import ContactDetail
from schedule_core.surface import ContactImportRow

COLUMNS = ("id", "name", "email", "phone", "notes", "emails", "phones")


def export_contacts(contacts: list[ContactDetail], fmt: str) -> str:
    records = [c.model_dump(mode="json") for c in contacts]
    if fmt == "json":
        return json.dumps(records, indent=2) + "\n"
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=COLUMNS)
    writer.writeheader()
    for record in records:
        for field in ("emails", "phones"):
            record[field] = json.dumps(record[field], ensure_ascii=False)
        writer.writerow({k: record[k] for k in COLUMNS})
    return stream.getvalue()


def csv_records(path: Path) -> list[dict]:
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        names = reader.fieldnames or []
        if len(set(names)) != len(names) or "name" not in names:
            raise ValueError("Missing name or repeated column in contact CSV")
        rows = list(reader)
    for row in rows:
        if None in row or None in row.values():
            raise ValueError("Contact CSV row does not match header")
        for field in ("emails", "phones"):
            if field in row:
                row[field] = json.loads(row[field])
        for key in ("id", "email", "phone", "notes"):
            if row.get(key) == "":
                row[key] = None
    return rows


def read_contacts(path: Path, fmt: str) -> list[ContactImportRow]:
    raw = json.loads(path.read_text()) if fmt == "json" else csv_records(path)
    if not isinstance(raw, list) or not all(isinstance(row, dict) for row in raw):
        raise ValueError("Contact import must be a list of objects")
    validated = []
    seen = set()
    for row in raw:
        row.pop("created_at", None)
        row.pop("updated_at", None)
        if row.get("email") == "":
            row["email"] = None
        contact = ContactImportRow.model_validate(row)
        if contact.id is not None:
            if contact.id in seen:
                raise ValueError("Duplicate contact ID in import")
            seen.add(contact.id)
        validated.append(contact)
    return validated
