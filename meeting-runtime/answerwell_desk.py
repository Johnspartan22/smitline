"""The receptionist's booking and payment tools during a call (answerwell.desk_tools).

One desk per call. It finds free times, books, and moves or cancels only the caller's own
appointments: those booked from the number they are calling from, by the refs my_appointments
gave on this call. Payment links are texted to that same number. Every answer is a short dict
the backend turns into words.
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

from answerwell import can_book, can_send_links
from booking import find_type, free_slots, parse_time, slot_open, slot_words

TOOL_NAMES = frozenset({'find_slots', 'book_appointment', 'my_appointments', 'move_appointment',
                        'cancel_appointment', 'send_payment_link'})


class ReceptionDesk:
    def __init__(self, plan, *, call_id, event=None):
        self.plan = plan
        self.profile = plan['profile']
        self.calendar = plan.get('calendar')
        self.caller = plan.get('callerNumber')
        self.call_id = call_id
        self._event = event or (lambda *args, **kwargs: None)
        self._refs = {}  # ref -> the caller's appointment, from my_appointments on this call
        self.booked = []  # what this call booked, moved, or canceled, for the summary

    def now(self):
        return self.plan['clock']()

    def _zone(self):
        return ZoneInfo(self.profile['hours']['timeZone'])

    async def handle(self, name, arguments):
        arguments = arguments or {}
        try:
            if name == 'send_payment_link':
                return await self._send_link(arguments)
            if not can_book(self.plan):
                return {'ok': False, 'error': 'Booking is not available on this call. Take a message.'}
            if name == 'find_slots':
                return await self._find(arguments)
            if name == 'book_appointment':
                return await self._book(arguments)
            if not self.caller:
                return {'ok': False, 'error': 'The number is withheld: take a message instead.'}
            if name == 'my_appointments':
                return await self._mine()
            if name == 'move_appointment':
                return await self._move(arguments)
            if name == 'cancel_appointment':
                return await self._cancel(arguments)
        except Exception as error:
            self._event('call.desk_failed', tool=name, code=type(error).__name__)
            return {'ok': False, 'error': 'The calendar could not be reached. Take a message.'}
        return {'ok': False, 'error': f'Unknown tool {name}.'}

    def _kind(self, arguments):
        kind = find_type(self.profile['booking'], arguments.get('type'))
        if kind is None:
            raise LookupError('unknown appointment type')
        return kind

    async def _busy(self, now):
        end = now + timedelta(days=self.profile['booking']['daysAhead'] + 1)
        return await self.calendar.busy(now, end)

    async def _find(self, arguments):
        try:
            kind = self._kind(arguments)
        except LookupError:
            return {'ok': False, 'error': 'That is not an appointment type we book.'}
        day = None
        if str(arguments.get('date') or '').strip():
            try:
                day = parse_time(arguments['date'] + 'T00:00', self.profile['hours']['timeZone']).date()
            except ValueError:
                return {'ok': False, 'error': 'The date must be YYYY-MM-DD.'}
        now = self.now()
        slots = free_slots(self.profile['hours'], self.profile['booking'], kind,
                           await self._busy(now), now, day=day)
        if not slots:
            return {'ok': True, 'slots': [], 'note': 'No free times then. Offer another day or '
                                                     'take a message.'}
        return {'ok': True, 'slots': [{'start': slot.isoformat(), 'say': slot_words(slot)}
                                      for slot in slots]}

    async def _check(self, kind, start_text):
        try:
            start = parse_time(start_text, self.profile['hours']['timeZone'])
        except ValueError:
            return None, {'ok': False, 'error': 'The start time must come from find_slots.'}
        now = self.now()
        if not slot_open(self.profile['hours'], self.profile['booking'], kind,
                         await self._busy(now), now, start):
            return None, {'ok': False, 'error': 'That time is no longer free. Find another.'}
        return start.astimezone(self._zone()), None

    async def _book(self, arguments):
        try:
            kind = self._kind(arguments)
        except LookupError:
            return {'ok': False, 'error': 'That is not an appointment type we book.'}
        name = ' '.join(str(arguments.get('name') or '').split())[:80]
        if not name:
            return {'ok': False, 'error': "Ask for the caller's name first."}
        start, refused = await self._check(kind, arguments.get('start'))
        if refused:
            return refused
        notes = ' '.join(str(arguments.get('notes') or '').split())[:500]
        description = '\n'.join(part for part in (
            f'Booked by phone for {name}.',
            f'Phone: {self.caller}' if self.caller else 'Phone: withheld',
            f'Notes: {notes}' if notes else '') if part)
        booked = await self.calendar.book(
            start=start, end=start + timedelta(minutes=kind['minutes']),
            title=f"{kind['name']}: {name}", description=description,
            phone=self.caller or '', call_id=self.call_id)
        self.booked.append({'action': 'booked', 'type': kind['name'], 'start': start.isoformat()})
        self._event('call.appointment_booked', type=kind['name'], start=start.isoformat())
        return {'ok': True, 'booked': f"{kind['name']} on {slot_words(start)}"}

    async def _mine(self):
        found = await self.calendar.bookings_for(self.caller, self.now())
        self._refs = {f'A{index}': item for index, item in enumerate(found, 1)}
        if not found:
            return {'ok': True, 'appointments': [],
                    'note': 'No upcoming appointments booked from this number.'}
        return {'ok': True, 'appointments': [
            {'ref': ref, 'what': item['title'], 'when': slot_words(item['start'].astimezone(self._zone()))}
            for ref, item in self._refs.items()]}

    def _ref(self, arguments):
        return self._refs.get(str(arguments.get('ref') or '').strip().upper())

    async def _move(self, arguments):
        item = self._ref(arguments)
        if item is None:
            return {'ok': False, 'error': 'Call my_appointments first and use one of its refs.'}
        length = item['end'] - item['start']
        kind = {'name': item['title'], 'minutes': max(5, int(length.total_seconds() // 60))}
        # Its own time is not busy for itself.
        start, refused = await self._check_excluding(kind, arguments.get('start'), item)
        if refused:
            return refused
        await self.calendar.move(item['id'], start=start, end=start + length)
        self.booked.append({'action': 'moved', 'type': item['title'], 'start': start.isoformat()})
        self._event('call.appointment_moved', start=start.isoformat())
        return {'ok': True, 'moved': f"{item['title']} to {slot_words(start)}"}

    async def _check_excluding(self, kind, start_text, item):
        try:
            start = parse_time(start_text, self.profile['hours']['timeZone'])
        except ValueError:
            return None, {'ok': False, 'error': 'The start time must come from find_slots.'}
        now = self.now()
        busy = [period for period in await self._busy(now)
                if not (period[0] == item['start'] and period[1] == item['end'])]
        if not slot_open(self.profile['hours'], self.profile['booking'], kind, busy, now, start):
            return None, {'ok': False, 'error': 'That time is not free. Find another.'}
        return start.astimezone(self._zone()), None

    async def _cancel(self, arguments):
        item = self._ref(arguments)
        if item is None:
            return {'ok': False, 'error': 'Call my_appointments first and use one of its refs.'}
        await self.calendar.cancel(item['id'])
        self._refs = {ref: other for ref, other in self._refs.items() if other is not item}
        self.booked.append({'action': 'canceled', 'type': item['title'],
                            'start': item['start'].isoformat()})
        self._event('call.appointment_canceled')
        return {'ok': True, 'canceled': f"{item['title']} on "
                                        f"{slot_words(item['start'].astimezone(self._zone()))}"}

    async def _send_link(self, arguments):
        if not can_send_links(self.plan):
            return {'ok': False, 'error': 'Payment links cannot be sent on this call. Take a message.'}
        wanted = str(arguments.get('link') or '').strip().casefold()
        link = next((item for item in self.profile['payments']['links']
                     if item['name'].casefold() == wanted), None)
        if link is None:
            return {'ok': False, 'error': 'That is not one of the payment links.'}
        business = self.profile['business']['name']
        body = f"{business}: here is your secure payment link for {link['name']}: {link['url']}"
        try:
            await self.plan['texter'](self.caller, body)
        except Exception as error:
            self._event('call.payment_link_failed', code=type(error).__name__)
            return {'ok': False, 'error': 'The text could not be sent. Take a message.'}
        self._event('call.payment_link_sent', link=link['name'])
        return {'ok': True, 'sent': f"the {link['name']} payment link, by text"}
