# ruff: noqa: INP001 -- db is an existing namespace package.
"""Contact address ownership guards for fresh profiles."""

from sqlalchemy import Connection


def email_guards() -> dict[str, str]:
    """DDL keyed by trigger name for installation and schema recognition."""
    guards = {}
    # The existing unique index covers preferred/preferred. Also protect old
    # scalar writers against taking a mailbox stored in a secondary slot.
    for action, operation in (("insert", "INSERT"), ("update", "UPDATE OF email, other_emails")):
        name = f"contact_unique_email_{action}"
        guards[name] = f"""
            CREATE TRIGGER IF NOT EXISTS {name}
            AFTER {operation} ON contact
            BEGIN
                SELECT RAISE(ABORT, 'Duplicate contact email') WHERE EXISTS (
                    WITH incoming(address) AS (
                        SELECT NEW.email WHERE NEW.email IS NOT NULL
                        UNION ALL SELECT json_extract(value,'$.value') FROM json_each(NEW.other_emails)
                    )
                    SELECT address FROM incoming GROUP BY address HAVING count(*) > 1
                    UNION ALL
                    SELECT email FROM contact WHERE id != NEW.id AND email IN incoming
                    UNION ALL
                    SELECT c.id FROM contact AS c, json_each(c.other_emails) AS e
                    WHERE c.id != NEW.id AND json_extract(e.value,'$.value') IN incoming
                );
            END
        """
    return guards


def guard_emails(connection: Connection) -> None:
    for ddl in email_guards().values():
        connection.exec_driver_sql(ddl)
