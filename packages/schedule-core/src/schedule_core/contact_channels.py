"""Translate between ordered public channels and the preferred/secondary slots."""

from sqlalchemy import ColumnElement, func, select
from sqlmodel import col

from schedule_core.db.models.contact import Contact


def apply_channels(contact: Contact, values: dict) -> None:
    """Consume channel patches, leaving ordinary columns for the caller."""
    for field in ("email", "phone"):
        plural = field + "s"
        if plural in values:
            entries = values.pop(plural)
            values.pop(field, None)
        elif field in values:
            value = values.pop(field)
            entries = contact.channels(field)
            if value is None:
                entries = entries[1:]
            elif entries:
                entries[0]["value"] = value
            else:
                entries = [{"value": value, "label": None}]
        else:
            continue
        if len({e["value"] for e in entries}) != len(entries):
            raise ValueError(
                f"Duplicate {field} value; send the complete list to change preference"
            )
        setattr(contact, field, entries[0]["value"] if entries else None)
        setattr(contact, field + "_label", entries[0]["label"] if entries else None)
        setattr(
            contact,
            "other_" + plural,
            [{"value": e["value"], "label": e["label"]} for e in entries[1:]],
        )


def email_matches(value: str, *, exact: bool = False) -> ColumnElement[bool]:
    """Match addresses only, not arbitrary strings in JSON labels."""
    entries = func.json_each(Contact.other_emails).table_valued("value")
    address = func.json_extract(entries.c.value, "$.value")

    def match(column: ColumnElement) -> ColumnElement[bool]:
        return column == value if exact else column.icontains(value, autoescape=True)

    return match(col(Contact.email)) | select(1).select_from(entries).where(match(address)).exists()
