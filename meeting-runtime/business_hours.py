"""Business hours for Answerwell's receptionist: open or closed now, and when it opens next.

Hours are kept in the business's own time zone, as people say them:

    {"timeZone": "America/New_York",
     "weekly": {"mon": [["09:00", "17:00"]], "sat": [["10:00", "14:00"]]},
     "closed": ["2026-12-25"]}

A day left out of `weekly` is closed all day; a day may have several ranges (a lunch break).
`closed` lists whole dates (holidays) in that time zone. The gateway works this out when the
call arrives and tells the voice, which never works out the time itself.
"""
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
HOURS_FIELDS = ('timeZone', 'weekly', 'closed')
CLOCK = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
MAX_RANGES = 4
MAX_CLOSED = 60
# How far ahead next_open looks: two weeks covers any holiday run.
LOOKAHEAD_DAYS = 14


def _clock(value, name):
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        raise ValueError(f'{name} must be a 24-hour time such as 09:00')
    hour, minute = value.split(':')
    return time(int(hour), int(minute))


def validate_hours(value):
    """Checked business hours, in the shape above; fails closed on anything else."""
    if not isinstance(value, dict):
        raise ValueError('hours must be an object')
    unknown = set(value) - set(HOURS_FIELDS)
    if unknown:
        raise ValueError('unknown hours fields: ' + ', '.join(sorted(unknown)))
    zone = value.get('timeZone')
    if not isinstance(zone, str) or not zone:
        raise ValueError('hours.timeZone is required, such as America/New_York')
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f'hours.timeZone is not a known time zone: {zone}') from None
    weekly = value.get('weekly') or {}
    if not isinstance(weekly, dict):
        raise ValueError('hours.weekly must be an object of days')
    unknown = set(weekly) - set(DAYS)
    if unknown:
        raise ValueError('unknown days in hours.weekly: ' + ', '.join(sorted(unknown))
                         + ' (use mon, tue, wed, thu, fri, sat, sun)')
    checked = {}
    for day, ranges in weekly.items():
        if not isinstance(ranges, list) or len(ranges) > MAX_RANGES:
            raise ValueError(f'hours.weekly.{day} must be a list of at most {MAX_RANGES} ranges')
        day_ranges = []
        for item in ranges:
            if not isinstance(item, list) or len(item) != 2:
                raise ValueError(f'each range in hours.weekly.{day} is ["HH:MM", "HH:MM"]')
            start = _clock(item[0], f'hours.weekly.{day}')
            end = _clock(item[1], f'hours.weekly.{day}')
            if end <= start:
                raise ValueError(f'a range in hours.weekly.{day} ends before it starts')
            day_ranges.append([item[0], item[1]])
        checked[day] = sorted(day_ranges)
    closed = value.get('closed') or []
    if not isinstance(closed, list) or len(closed) > MAX_CLOSED:
        raise ValueError(f'hours.closed must be a list of at most {MAX_CLOSED} dates')
    for item in closed:
        try:
            date.fromisoformat(item)
        except (TypeError, ValueError):
            raise ValueError('each date in hours.closed is YYYY-MM-DD') from None
    return {'timeZone': zone, 'weekly': checked, 'closed': sorted(set(closed))}


def _ranges_on(hours, day):
    if day.isoformat() in hours.get('closed', ()):
        return []
    return [(_clock(start, 'start'), _clock(end, 'end'))
            for start, end in hours['weekly'].get(DAYS[day.weekday()], ())]


def _local(hours, now):
    return now.astimezone(ZoneInfo(hours['timeZone']))


def is_open(hours, now):
    """Whether the business is open at `now` (an aware datetime). No hours: always open."""
    if not hours:
        return True
    local = _local(hours, now)
    moment = local.time().replace(second=0, microsecond=0)
    return any(start <= moment < end for start, end in _ranges_on(hours, local.date()))


def next_open(hours, now):
    """When the business next opens after `now`, in its time zone; None when it never does
    within two weeks (or has no hours)."""
    if not hours:
        return None
    local = _local(hours, now)
    zone = local.tzinfo
    for offset in range(LOOKAHEAD_DAYS + 1):
        day = local.date() + timedelta(days=offset)
        for start, _end in _ranges_on(hours, day):
            opening = datetime.combine(day, start, tzinfo=zone)
            if opening > local:
                return opening
    return None


def _clock_words(moment):
    hour = moment.hour % 12 or 12
    suffix = 'AM' if moment.hour < 12 else 'PM'
    return f'{hour}:{moment.minute:02d} {suffix}' if moment.minute else f'{hour} {suffix}'


def when_words(opening, now):
    """"today at 9 AM", "tomorrow at 9:30 AM", "Monday at 9 AM", "Monday, December 28 at 9 AM"."""
    if opening is None:
        return None
    local_now = now.astimezone(opening.tzinfo)
    days = (opening.date() - local_now.date()).days
    clock = _clock_words(opening)
    if days == 0:
        return f'today at {clock}'
    if days == 1:
        return f'tomorrow at {clock}'
    name = DAY_NAMES[opening.weekday()]
    if days < 7:
        return f'{name} at {clock}'
    return f'{name}, {opening.strftime("%B")} {opening.day} at {clock}'


def hours_words(hours):
    """The weekly hours in a line the voice can read: "Monday 9 AM to 5 PM; ..."; closed days
    are left out."""
    if not hours:
        return ''
    parts = []
    for index, day in enumerate(DAYS):
        ranges = hours['weekly'].get(day)
        if not ranges:
            continue
        spans = ' and '.join(
            f'{_clock_words(_clock(start, "start"))} to {_clock_words(_clock(end, "end"))}'
            for start, end in ranges)
        parts.append(f'{DAY_NAMES[index]} {spans}')
    text = '; '.join(parts) if parts else 'no regular hours'
    return f'{text} ({hours["timeZone"]} time)'
