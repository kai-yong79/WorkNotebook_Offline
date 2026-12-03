from datetime import date

COLORS = {"green": "초록", "blue": "파랑", "purple": "보라", "orange": "주황", "pink": "분홍"}
FILTERS = {"": "전체", "open": "미완료", "done": "완료"}
WEEK_TRACK_LIMIT = 3


def deadline_view(row, today):
    task = dict(row)
    first, last = date.fromisoformat(task["start_day"]), date.fromisoformat(task["end_day"])
    if task["completed_at"]:
        status, status_class = "완료", "done"
    elif last < today:
        status, status_class = "기한 지남", "overdue"
    elif last == today:
        status, status_class = "오늘 마감", "due"
    elif first > today:
        status, status_class = "예정", "planned"
    else:
        status, status_class = "진행 중", "open"
    task.update(first=first, last=last, status=status, status_class=status_class)
    return task


def intersecting(connection, first, last, today, status=""):
    qualifier = {"open": "AND completed_at=''", "done": "AND completed_at<>''"}.get(status, "")
    rows = connection.execute(
        "SELECT * FROM deadlines WHERE start_day<=? AND end_day>=? "
        f"{qualifier} ORDER BY start_day,end_day,id", (last.isoformat(), first.isoformat()),
    )
    return [deadline_view(row, today) for row in rows]


def parts_for_ranges(ranges, size):
    parts = []
    cursor = 0
    for start, end, task, earlier, later in ranges:
        if start > cursor:
            parts.append((start - cursor, None, False, False))
        parts.append((end - start + 1, task, earlier, later))
        cursor = end + 1
    if cursor < size:
        parts.append((size - cursor, None, False, False))
    return parts


def span_in(task, first, last):
    start, end = max(task["first"], first), min(task["last"], last)
    return ((start - first).days, (end - first).days, task,
            task["first"] < first, task["last"] > last)


def calendar_periods(connection, weeks, today):
    deadlines = intersecting(connection, weeks[0][0][0], weeks[-1][-1][0], today)
    periods = []
    for week in weeks:
        first, last = week[0][0], week[-1][0]
        ranges = [span_in(task, first, last) for task in deadlines
                  if first <= task["last"] and task["first"] <= last]
        ranges.sort(key=lambda item: (item[0], -(item[1] - item[0]), item[2]["id"]))
        tracks = []
        hidden = 0
        for span in ranges:
            for track in tracks:
                if track[-1][1] < span[0]:
                    track.append(span)
                    break
            else:
                if len(tracks) == WEEK_TRACK_LIMIT:
                    hidden += 1
                else:
                    tracks.append([span])
        periods.append(([parts_for_ranges(track, len(week)) for track in tracks], hidden))
    return periods


def timeline_parts(task, first, last):
    return parts_for_ranges([span_in(task, first, last)], (last - first).days + 1)
