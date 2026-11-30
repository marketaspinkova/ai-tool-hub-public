"""The administrator's activity log in readable form: UTC times, chat conversations grouped
together, and table rows with their IDs last."""

from datetime import datetime, timezone


def display_time(value):
    if not value:
        return ""
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if stamp.tzinfo:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


def conversation_groups(rows):
    """Group newest-first input, displaying each conversation oldest first."""
    groups = {}
    for row in rows:
        key = (row.get("account"), row.get("conversation") or row["id"])
        groups.setdefault(key, []).append(row)
    return [list(reversed(group)) for group in groups.values()]
