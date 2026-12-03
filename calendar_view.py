from calendar import Calendar
from datetime import date, timedelta

REPEATS = {"": "반복 없음", "daily": "매일", "weekly": "매주", "monthly": "매월", "yearly": "매년"}


def month_of(value):
    today = date.today()
    try:
        requested = date.fromisoformat(f"{value}-01")
        if 1901 <= requested.year <= 9998:
            return requested
    except ValueError:
        pass
    return today.replace(day=1)


def adjacent_month(month, offset):
    index = month.year * 12 + month.month - 1 + offset
    year, number = divmod(index, 12)
    return f"{year:04}-{number + 1:02}" if 1901 <= year <= 9998 else ""


def matches(day, original, repeat):
    if repeat == "daily":
        return True
    if repeat == "weekly":
        return day.weekday() == original.weekday()
    if repeat == "monthly":
        return day.day == original.day
    if repeat == "yearly":
        return (day.month, day.day) == (original.month, original.day)
    return day == original


def occurrences(events, first, last):
    output = []
    for event in events:
        original = date.fromisoformat(event["start_day"])
        duration = date.fromisoformat(event["end_day"]) - original
        end = date.fromisoformat(event["repeat_until"]) if event["repeat_until"] else last
        current = max(original, first - duration)
        end = min(end, last)
        if not event["repeat"]:
            end = min(end, original)
        while current <= end:
            if matches(current, original, event["repeat"]):
                output.append((current, current + duration, event))
            current += timedelta(days=1)
    return sorted(output, key=lambda item: (item[0], item[2]["start_time"], item[2]["id"]))


def make_calendar(events, month):
    weeks = Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)
    slots = occurrences(events, weeks[0][0], weeks[-1][-1])
    return [[(day, list({event["id"]: event for start, end, event in slots if start <= day <= end}.values()))
             for day in week] for week in weeks]
