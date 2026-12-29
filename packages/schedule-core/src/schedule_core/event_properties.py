"""Structured, public VEVENT attributes. DISPLAY alarms are data, never actions."""

from datetime import datetime, timedelta

from icalendar import Alarm, Event

from .contracts import DisplayAlarm, EventProperties

FIELDS = {
    "CREATED": "created",
    "STATUS": "status",
    "TRANSP": "transparency",
    "CLASS": "visibility",
    "PRIORITY": "priority",
}


def read_alarm(alarm: Alarm) -> DisplayAlarm:
    if (
        alarm.name != "VALARM"
        or alarm.errors
        or alarm.subcomponents
        or set(alarm) - {"REPEAT", "DURATION"} != {"DESCRIPTION", "ACTION", "TRIGGER"}
        or any(isinstance(p, list) for p in alarm.values())
        or alarm["ACTION"] != "DISPLAY"
        or any(value.params for key, value in alarm.items() if key != "TRIGGER")
    ):
        raise ValueError("Expected a single DISPLAY trigger and description")
    duration = alarm.decoded("DURATION", None)
    common = {
        "description": str(alarm["DESCRIPTION"]),
        "repeat": alarm.get("REPEAT"),
        "interval_seconds": duration // timedelta(seconds=1) if duration is not None else None,
    }
    trigger = alarm["TRIGGER"]
    if isinstance(trigger.dt, datetime):
        if trigger.params != {"VALUE": "DATE-TIME"} or str(trigger.dt.tzinfo) != "UTC":
            raise ValueError("Absolute triggers require UTC")
        return DisplayAlarm(**common, absolute=trigger.dt)
    if (
        not isinstance(trigger.dt, timedelta)
        or set(trigger.params) - {"VALUE", "RELATED"}
        or trigger.params.get("VALUE", "DURATION") != "DURATION"
    ):
        raise ValueError("Unsupported relative trigger")
    return DisplayAlarm(
        **common,
        offset_seconds=trigger.dt // timedelta(seconds=1),
        related=trigger.params.get("RELATED", "START"),
    )


def read_properties(component: Event) -> EventProperties | None:
    values = {field: component[key] for key, field in FIELDS.items() if key in component}
    if "CREATED" in component:
        created = component.decoded("CREATED")
        if not isinstance(created, datetime) or str(created.tzinfo) != "UTC":
            raise ValueError("CREATED requires a UTC date-time")
        values["created"] = created
    alarms = [read_alarm(a) for a in component.subcomponents]
    if any(a.related == "END" for a in alarms) and not (component.keys() & {"DTEND", "DURATION"}):
        raise ValueError("End-relative alarms require an explicit end")
    return EventProperties(**values, alarms=alarms) if values or alarms else None


def add_properties(component: Event, properties: EventProperties | None) -> None:
    if properties is None:
        return
    for key, field in FIELDS.items():
        value = getattr(properties, field)
        if value is not None:
            component.add(key, value)
    for alarm in properties.alarms:
        child = Alarm()
        child.add("ACTION", "DISPLAY")
        child.add("DESCRIPTION", alarm.description)
        if alarm.repeat is not None and alarm.interval_seconds is not None:
            child.add("REPEAT", alarm.repeat)
            child.add("DURATION", timedelta(seconds=alarm.interval_seconds))
        if alarm.absolute is not None:
            child.add("TRIGGER", alarm.absolute, parameters={"VALUE": "DATE-TIME"})
        elif alarm.offset_seconds is not None:
            child.add(
                "TRIGGER",
                timedelta(seconds=alarm.offset_seconds),
                parameters={"RELATED": "END"} if alarm.related == "END" else {},
            )
        component.add_component(child)
