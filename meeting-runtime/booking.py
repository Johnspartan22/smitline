"""Appointment booking for Answerwell's receptionist: free slots, and a calendar to book them in.

Slots come from the business's hours (business_hours.py) crossed with the calendar's busy times,
the appointment's length, a buffer around other appointments, and how far ahead and how soon
bookings may be made. The calendar is behind a small interface (find busy times, book, list a
caller's bookings, move, cancel), so other calendars can follow Google's.

Every booking keeps the caller's number in the event's private properties: a caller can move or
cancel only bookings made from the number they are calling from.
"""
import json
import time as clock
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from business_hours import DAYS, _clock

BOOKING_FIELDS = ('calendarId', 'types', 'bufferMinutes', 'daysAhead', 'minNoticeHours')
TYPE_FIELDS = ('name', 'minutes', 'description')
MAX_TYPES = 10
MAX_SLOTS = 3
# Slots start on this grid, in minutes past the hour.
GRID_MINUTES = 15
PHONE_PROPERTY = 'answerwellPhone'
CALL_PROPERTY = 'answerwellCall'


def validate_booking(value, text):
    """Checked booking settings; `text` is answerwell's text check (briefing._text)."""
    if not isinstance(value, dict):
        raise ValueError('booking must be an object')
    unknown = set(value) - set(BOOKING_FIELDS)
    if unknown:
        raise ValueError('unknown booking fields: ' + ', '.join(sorted(unknown)))
    types = value.get('types')
    if not isinstance(types, list) or not 1 <= len(types) <= MAX_TYPES:
        raise ValueError(f'booking.types must list 1 to {MAX_TYPES} appointment types')
    checked, names = [], set()
    for item in types:
        if not isinstance(item, dict) or set(item) - set(TYPE_FIELDS):
            raise ValueError('each booking type is {"name", "minutes", "description"}')
        name = text(item.get('name'), 'booking.types.name', 60, required=True)
        if name.casefold() in names:
            raise ValueError(f'booking type {name} is listed twice')
        names.add(name.casefold())
        minutes = item.get('minutes')
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 5 <= minutes <= 480:
            raise ValueError('booking.types.minutes must be a whole number from 5 to 480')
        checked.append({'name': name, 'minutes': minutes,
                        'description': text(item.get('description'), 'booking.types.description', 300)})

    def number(key, default, low, high):
        found = value.get(key, default)
        if not isinstance(found, int) or isinstance(found, bool) or not low <= found <= high:
            raise ValueError(f'booking.{key} must be a whole number from {low} to {high}')
        return found
    calendar = text(value.get('calendarId'), 'booking.calendarId', 200) or 'primary'
    return {'calendarId': calendar, 'types': checked,
            'bufferMinutes': number('bufferMinutes', 0, 0, 120),
            'daysAhead': number('daysAhead', 14, 1, 90),
            'minNoticeHours': number('minNoticeHours', 2, 0, 168)}


def find_type(booking, name):
    wanted = str(name or '').strip().casefold()
    return next((item for item in booking['types'] if item['name'].casefold() == wanted), None)


def _overlaps(start, end, busy, buffer):
    return any(start < b_end + buffer and end > b_start - buffer for b_start, b_end in busy)


def free_slots(hours, booking, kind, busy, now, *, day=None, limit=MAX_SLOTS):
    """Up to `limit` free start times (aware datetimes in the business's zone) for an appointment
    of `kind`, from the first allowed moment on, or only on `day` (a date). Spread out: at most
    two on one day, so the caller hears a choice of days."""
    zone = ZoneInfo(hours['timeZone'])
    local_now = now.astimezone(zone)
    earliest = local_now + timedelta(hours=booking['minNoticeHours'])
    last_day = local_now.date() + timedelta(days=booking['daysAhead'])
    length = timedelta(minutes=kind['minutes'])
    buffer = timedelta(minutes=booking['bufferMinutes'])
    busy = [(b_start.astimezone(zone), b_end.astimezone(zone)) for b_start, b_end in busy]
    found, per_day = [], {}
    current = local_now.date() if day is None else day
    while current <= last_day and len(found) < limit:
        if current.isoformat() not in hours.get('closed', ()):
            for start_text, end_text in hours['weekly'].get(DAYS[current.weekday()], ()):
                start = datetime.combine(current, _clock(start_text, 'start'), tzinfo=zone)
                end = datetime.combine(current, _clock(end_text, 'end'), tzinfo=zone)
                slot = start
                while slot + length <= end and len(found) < limit:
                    if (slot >= earliest and per_day.get(current, 0) < 2
                            and not _overlaps(slot, slot + length, busy, buffer)):
                        found.append(slot)
                        per_day[current] = per_day.get(current, 0) + 1
                        # The next offer on this day is a while later, not the next 15 minutes.
                        slot += max(length, timedelta(hours=2))
                        continue
                    slot += timedelta(minutes=GRID_MINUTES)
        if day is not None:
            break
        current += timedelta(days=1)
    return found


def slot_open(hours, booking, kind, busy, now, start):
    """Whether `start` is a time free_slots could offer (inside hours, free, allowed)."""
    zone = ZoneInfo(hours['timeZone'])
    start = start.astimezone(zone)
    earliest = now.astimezone(zone) + timedelta(hours=booking['minNoticeHours'])
    end = start + timedelta(minutes=kind['minutes'])
    if start < earliest or start.date() > now.astimezone(zone).date() + timedelta(
            days=booking['daysAhead']):
        return False
    if start.date().isoformat() in hours.get('closed', ()):
        return False
    inside = any(
        datetime.combine(start.date(), _clock(a, 'start'), tzinfo=zone) <= start
        and end <= datetime.combine(start.date(), _clock(b, 'end'), tzinfo=zone)
        for a, b in hours['weekly'].get(DAYS[start.weekday()], ()))
    return inside and not _overlaps(start, end, busy, timedelta(minutes=booking['bufferMinutes']))


def slot_words(slot):
    """"Tuesday, October 6 at 10:30 AM"."""
    hour = slot.hour % 12 or 12
    minutes = f':{slot.minute:02d}' if slot.minute else ''
    suffix = 'AM' if slot.hour < 12 else 'PM'
    return f'{slot.strftime("%A")}, {slot.strftime("%B")} {slot.day} at {hour}{minutes} {suffix}'


def parse_time(value, zone):
    """An ISO 8601 start time; a time without an offset is in the business's zone."""
    moment = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo(zone))
    return moment


# Google Calendar ------------------------------------------------------------------------

TOKEN_URL = 'https://oauth2.googleapis.com/token'
API = 'https://www.googleapis.com/calendar/v3'


class CalendarError(Exception):
    """The calendar refused or could not be reached; the message is safe to log."""


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class GoogleCalendar:
    """Google Calendar through its REST API, with an OAuth refresh token the owner granted
    (scope https://www.googleapis.com/auth/calendar.events plus freebusy). `request` is
    async (method, url, headers, body) -> (status, json), for tests."""

    def __init__(self, *, client_id, client_secret, refresh_token, calendar_id='primary',
                 request=None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.calendar_id = calendar_id
        self._request = request or self._aiohttp_request
        self._token = None
        self._token_until = 0

    @staticmethod
    async def _aiohttp_request(method, url, headers, body):
        from aiohttp import ClientSession, ClientTimeout
        async with ClientSession(timeout=ClientTimeout(total=20)) as session:
            async with session.request(method, url, headers=headers, data=body) as response:
                text = await response.text()
                try:
                    data = json.loads(text) if text else {}
                except ValueError:
                    data = {}
                return response.status, data

    async def _access_token(self):
        if self._token and clock.monotonic() < self._token_until:
            return self._token
        body = urlencode({'grant_type': 'refresh_token', 'client_id': self.client_id,
                          'client_secret': self.client_secret,
                          'refresh_token': self.refresh_token})
        status, data = await self._request(
            'POST', TOKEN_URL, {'Content-Type': 'application/x-www-form-urlencoded'}, body)
        if status >= 400 or not data.get('access_token'):
            raise CalendarError('Google sign-in failed: connect the calendar again.')
        self._token = data['access_token']
        self._token_until = clock.monotonic() + max(60, int(data.get('expires_in') or 3600) - 60)
        return self._token

    async def _call(self, method, path, payload=None, query=None):
        token = await self._access_token()
        url = API + path + (('?' + urlencode(query)) if query else '')
        headers = {'Authorization': f'Bearer {token}'}
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload)
        status, data = await self._request(method, url, headers, body)
        if status >= 400:
            raise CalendarError(f'Google Calendar answered {status}.')
        return data

    def _events(self, suffix=''):
        return f'/calendars/{quote(self.calendar_id, safe="")}/events{suffix}'

    async def busy(self, start, end):
        data = await self._call('POST', '/freeBusy', {
            'timeMin': _iso(start), 'timeMax': _iso(end), 'items': [{'id': self.calendar_id}]})
        periods = ((data.get('calendars') or {}).get(self.calendar_id) or {}).get('busy') or []
        return [(parse_time(item['start'], 'UTC'), parse_time(item['end'], 'UTC'))
                for item in periods]

    async def book(self, *, start, end, title, description, phone, call_id):
        data = await self._call('POST', self._events(), {
            'summary': title, 'description': description,
            'start': {'dateTime': _iso(start)}, 'end': {'dateTime': _iso(end)},
            'extendedProperties': {'private': {PHONE_PROPERTY: phone, CALL_PROPERTY: call_id}},
        })
        return {'id': data.get('id'), 'start': start, 'title': title}

    async def bookings_for(self, phone, after):
        data = await self._call('GET', self._events(), query={
            'privateExtendedProperty': f'{PHONE_PROPERTY}={phone}',
            'timeMin': _iso(after), 'singleEvents': 'true', 'orderBy': 'startTime',
            'maxResults': '10'})
        found = []
        for item in data.get('items') or ():
            when = (item.get('start') or {}).get('dateTime')
            if not when or item.get('status') == 'cancelled':
                continue
            found.append({'id': item.get('id'), 'title': item.get('summary') or '',
                          'start': parse_time(when, 'UTC'),
                          'end': parse_time((item.get('end') or {}).get('dateTime') or when, 'UTC')})
        return found

    async def move(self, event_id, *, start, end):
        await self._call('PATCH', self._events('/' + quote(event_id, safe='')), {
            'start': {'dateTime': _iso(start)}, 'end': {'dateTime': _iso(end)}})

    async def cancel(self, event_id):
        await self._call('DELETE', self._events('/' + quote(event_id, safe='')))
