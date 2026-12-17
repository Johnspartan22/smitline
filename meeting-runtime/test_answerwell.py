"""Answerwell: business hours, the profile, choosing a mode, and what each mode's voice is told.

The reference caller is Jon Doe, Simon's landlord, on the fake number +1 555 555 0100: a saved
contact the receptionist greets by name and knows the relationship of. Nobody is phoned.
"""
import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from answerwell import (ProfileUnreadable, answer_brief, casual_instructions, choose_mode,
                        disclosure_greeting, load_profile, opening_cue_for, plan_call,
                        reachable_staff, receptionist_instructions, redact, summary_email,
                        summary_sms, transfer_tool, transfer_whisper, validate_profile,
                        wants_summary, can_book, can_send_links, desk_tools)
from answerwell_desk import ReceptionDesk
from booking import GoogleCalendar, free_slots, slot_words
from business_hours import hours_words, is_open, next_open, validate_hours, when_words
from contacts import ContactBook
from phone_gateway import create_gateway_app
from test_phone import (PUBLIC, FakeLive, FakeTwilioSocket, PhoneHarness, compute_signature,
                        until)

JON = '+15555550100'
SIMON = '+15555550111'
BUSINESS_LINE = '+15005550006'  # the harness's Twilio number
JOE_LINE = '+15555550122'
STRANGER = '+15555550133'
ANA = '+15555550144'

HOURS = {'timeZone': 'America/New_York',
         'weekly': {day: [['09:00', '17:00']] for day in ('mon', 'tue', 'wed', 'thu', 'fri')},
         'closed': ['2026-12-25']}

PROFILE = {
    'version': 1,
    'business': {'name': 'Newsome Property Services', 'address': '12 High St',
                 'description': 'Property maintenance and lettings.'},
    'greeting': 'Thanks for calling Newsome Property Services',
    'services': ['Boiler servicing, from $90', 'Lettings and viewings'],
    'faqs': [{'q': 'Is there parking?', 'a': 'Yes, two free spaces behind the office.'}],
    'hours': HOURS,
    'neverShare': ["Tenants' addresses"],
    'staff': [{'name': 'Simon Newsome', 'role': 'owner', 'phone': SIMON,
               'handles': 'callers who ask for Simon, and his landlord Jon Doe'},
              {'name': 'Ana Ruiz', 'role': 'on-call engineer', 'phone': ANA,
               'handles': 'urgent repairs: no heat, leaks, no power', 'duringHoursOnly': False}],
    'summaries': {'sms': [SIMON], 'email': ['office@example.com']},
    'booking': {'types': [{'name': 'Viewing', 'minutes': 30},
                          {'name': 'Boiler service', 'minutes': 60}],
                'bufferMinutes': 10, 'daysAhead': 14, 'minNoticeHours': 2},
    'payments': {'links': [{'name': 'Boiler service deposit',
                            'url': 'https://buy.stripe.com/test_deposit'}]},
    'casual': {'numbers': [JOE_LINE], 'notes': 'Simon follows football.'},
}

ENV = {'SMITLINE_OWNER_NAME': 'Simon', 'SMITLINE_OWNER_PHONE': SIMON}

# Wednesday 2026-09-30, 2 PM in New York (the phone harness's clock).
OPEN = datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc)
# Wednesday 2026-09-30, 8 PM in New York.
CLOSED = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)

JON_CONTACT = {'name': 'Jon Doe', 'relationship': 'landlord',
               'notes': "Simon's landlord. Put through to Simon during hours."}


class FakeCalendar:
    """A calendar in memory: busy periods, and bookings with the number they were made from."""

    def __init__(self, busy=()):
        self.busy_periods = list(busy)
        self.events = {}
        self.calls = []

    async def busy(self, start, end):
        return list(self.busy_periods) + [(e['start'], e['end']) for e in self.events.values()]

    async def book(self, *, start, end, title, description, phone, call_id):
        event_id = f'ev{len(self.events) + 1}'
        self.events[event_id] = {'id': event_id, 'start': start, 'end': end, 'title': title,
                                 'description': description, 'phone': phone}
        return {'id': event_id}

    async def bookings_for(self, phone, after):
        return [dict(e) for e in self.events.values() if e['phone'] == phone and e['start'] > after]

    async def move(self, event_id, *, start, end):
        self.events[event_id].update(start=start, end=end)

    async def cancel(self, event_id):
        del self.events[event_id]


def plan(caller=JON, called=BUSINESS_LINE, now=OPEN, contact=JON_CONTACT, profile=None,
         calendar=None, texts=None):
    checked = validate_profile(profile or PROFILE)
    result = plan_call(checked, called=called, caller=caller, owner_phone=SIMON,
                       owner_name='Simon', now=now)
    result['contact'] = contact
    result['clock'] = lambda: now
    result['calendar'] = calendar
    if texts is not None:
        async def texter(to, body):
            texts.append((to, body))
        result['texter'] = texter
    return result


class BusinessHoursTests(unittest.TestCase):
    def setUp(self):
        self.hours = validate_hours(HOURS)

    def test_open_and_closed(self):
        self.assertTrue(is_open(self.hours, OPEN))
        self.assertFalse(is_open(self.hours, CLOSED))
        # 5 PM sharp is closed; 9 AM sharp is open.
        self.assertFalse(is_open(self.hours, datetime(2026, 9, 30, 21, 0, tzinfo=timezone.utc)))
        self.assertTrue(is_open(self.hours, datetime(2026, 9, 30, 13, 0, tzinfo=timezone.utc)))
        # Weekends and holidays are closed.
        self.assertFalse(is_open(self.hours, datetime(2026, 10, 3, 15, 0, tzinfo=timezone.utc)))
        self.assertFalse(is_open(self.hours, datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)))
        # No hours: always open.
        self.assertTrue(is_open(None, CLOSED))

    def test_next_open_in_words(self):
        self.assertEqual(when_words(next_open(self.hours, CLOSED), CLOSED), 'tomorrow at 9 AM')
        early = datetime(2026, 9, 30, 11, 0, tzinfo=timezone.utc)  # 7 AM in New York
        self.assertEqual(when_words(next_open(self.hours, early), early), 'today at 9 AM')
        friday_night = datetime(2026, 10, 3, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(when_words(next_open(self.hours, friday_night), friday_night),
                         'Monday at 9 AM')
        christmas_eve = datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc)  # Thursday 6 PM
        self.assertEqual(when_words(next_open(self.hours, christmas_eve), christmas_eve),
                         'Monday at 9 AM')  # Christmas Friday is closed, then the weekend

    def test_hours_in_words(self):
        self.assertTrue(hours_words(self.hours).startswith('Monday 9 AM to 5 PM; Tuesday'))
        self.assertIn('(America/New_York time)', hours_words(self.hours))

    def test_bad_hours_are_refused(self):
        for bad in ({'weekly': {}},
                    {'timeZone': 'Mars/Olympus'},
                    {'timeZone': 'UTC', 'weekly': {'monday': [['09:00', '17:00']]}},
                    {'timeZone': 'UTC', 'weekly': {'mon': [['17:00', '09:00']]}},
                    {'timeZone': 'UTC', 'weekly': {'mon': [['9am', '5pm']]}},
                    {'timeZone': 'UTC', 'closed': ['Christmas']},
                    {'timeZone': 'UTC', 'open247': True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_hours(bad)


class ProfileTests(unittest.TestCase):
    def test_profile_fails_closed(self):
        for bad in (dict(PROFILE, coupons=[]),
                    dict(PROFILE, booking={'types': []}),
                    dict(PROFILE, payments={'links': [{'name': 'x', 'url': 'http://pay.example'}]}),
                    dict(PROFILE, staff=[{'name': 'Simon'}]),  # no phone
                    dict(PROFILE, staff=[{'name': 'Simon', 'phone': SIMON, 'pager': '1'}]),
                    dict(PROFILE, staff=[{'name': 'Simon', 'phone': SIMON}, {'name': 'simon', 'phone': JON}]),
                    dict(PROFILE, summaries={'email': ['not an address']}),
                    dict(PROFILE, summaries={'fax': ['+15555550111']}),
                    dict(PROFILE, defaultMode='robot'),
                    dict({k: v for k, v in PROFILE.items() if k != 'booking'}, afterHours='book'),
                    dict(PROFILE, business={'name': 'X', 'ceo': 'Y'}),
                    dict(PROFILE, faqs=[{'question': 'x', 'answer': 'y'}]),
                    dict(PROFILE, casual={'numbers': ['not a number']}),
                    dict(PROFILE, casual={'maxMinutes': 600}),
                    {'version': 1}):  # business mode needs a business
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_profile(bad)
        # Casual only needs no business.
        self.assertEqual(validate_profile({'defaultMode': 'casual'})['casual']['name'], 'Joe')

    def test_profile_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'answerwell.json'
            self.assertIsNone(load_profile(path))
            path.write_text(json.dumps(PROFILE))
            self.assertEqual(load_profile(path)['business']['name'], 'Newsome Property Services')
            path.write_text('{"version": 1, "staff": []}')
            with self.assertRaises(ProfileUnreadable):
                load_profile(path)


class ModeTests(unittest.TestCase):
    def setUp(self):
        self.profile = validate_profile(PROFILE)

    def test_mode_choice(self):
        def mode(called, caller):
            return choose_mode(self.profile, called=called, caller=caller, owner_phone=SIMON)
        self.assertEqual(mode(BUSINESS_LINE, JON), 'business')
        self.assertEqual(mode(BUSINESS_LINE, STRANGER), 'business')
        self.assertEqual(mode(JOE_LINE, STRANGER), 'casual')  # Joe's own number
        self.assertEqual(mode(BUSINESS_LINE, SIMON), 'casual')  # the owner's own phone
        no_owner = validate_profile(dict(PROFILE, casual={'ownerPhone': False}))
        self.assertEqual(choose_mode(no_owner, called=BUSINESS_LINE, caller=SIMON,
                                     owner_phone=SIMON), 'business')
        listed = validate_profile(dict(PROFILE, casual={'callers': [JON]}))
        self.assertEqual(choose_mode(listed, called=BUSINESS_LINE, caller=JON,
                                     owner_phone=SIMON), 'casual')


class ReceptionistTests(unittest.TestCase):
    def test_jon_doe_the_landlord_is_greeted_by_name_with_the_disclosure(self):
        answer = plan()
        brief = answer_brief(answer, JON)
        self.assertEqual((brief.on_behalf_of, brief.to), ('Newsome Property Services', JON))
        text = receptionist_instructions(brief, answer, contact=JON_CONTACT)
        first = text.split('\n\n')[0]
        self.assertIn('"Thanks for calling Newsome Property Services, this is Newsome Property '
                      "Services's AI assistant. How can I help?\"", first)
        self.assertIn("The caller is Jon Doe, Simon's landlord: greet them by first name.", text)
        # His notes are not read out in the greeting.
        self.assertNotIn('Put through to Simon', first)
        self.assertIn('Newsome Property Services is open right now.', text)
        self.assertIn('Yes, two free spaces behind the office.', text)
        self.assertIn("Never share:\n- Tenants' addresses", text)
        self.assertIn('plainly that you are an AI assistant', text)
        self.assertIn('never ask for, repeat, or note card numbers', text)

    def test_the_disclosure_is_added_whatever_the_greeting_says(self):
        profile = validate_profile(dict(PROFILE, greeting='Hello, Newsome here!'))
        self.assertEqual(disclosure_greeting(profile), "Hello, Newsome here, this is Newsome "
                         "Property Services's AI assistant. How can I help?")
        profile = validate_profile({k: v for k, v in PROFILE.items() if k != 'greeting'})
        self.assertTrue(disclosure_greeting(profile).startswith(
            'Thanks for calling Newsome Property Services, this is'))

    def test_an_unknown_caller_gets_the_plain_greeting(self):
        answer = plan(caller=STRANGER, contact=None)
        text = receptionist_instructions(answer_brief(answer, STRANGER), answer)
        self.assertNotIn('The caller is', text)
        self.assertIn('AI assistant. How can I help?', text)

    def test_after_hours_jon_doe_is_told_it_is_closed_and_leaves_a_message(self):
        answer = plan(now=CLOSED)
        self.assertEqual((answer['open'], answer['opens']), (False, 'tomorrow at 9 AM'))
        text = receptionist_instructions(answer_brief(answer, JON), answer, contact=JON_CONTACT)
        self.assertIn('Right now Newsome Property Services is closed. It opens again tomorrow at '
                      '9 AM.', text)
        self.assertIn('take a message', text)
        cue = opening_cue_for(answer)
        self.assertIn('closed right now and opens again tomorrow at 9 AM', cue)

    def test_a_recorded_call_says_so(self):
        answer = plan()
        text = receptionist_instructions(answer_brief(answer, JON), answer, recording=True)
        self.assertIn('say in your first sentence that the call is recorded', text)
        self.assertIn('and that the call is recorded', opening_cue_for(answer, recording=True))

    def test_withheld_numbers_are_answered(self):
        answer = plan(caller='anonymous', contact=None)
        brief = answer_brief(answer, 'anonymous', own_number=BUSINESS_LINE)
        self.assertEqual(brief.to, BUSINESS_LINE)


class RegularJoeTests(unittest.TestCase):
    def test_joe_answers_like_a_person(self):
        answer = plan(caller=STRANGER, called=JOE_LINE, contact=None)
        self.assertEqual(answer['mode'], 'casual')
        brief = answer_brief(answer, STRANGER)
        self.assertEqual(brief.max_minutes, 30)
        text = casual_instructions(brief, answer)
        first = text.split('\n\n')[0]
        self.assertIn('"Hey, it\'s Joe. What\'s up?"', first)
        self.assertNotIn('AI', first)  # no disclosure in the greeting
        self.assertIn('Hey, it\'s Joe. What\'s up?', opening_cue_for(answer))
        self.assertNotIn('AI', opening_cue_for(answer))
        # But he never claims to be human when sincerely asked.
        self.assertIn('tell them plainly that you are an AI', text)
        self.assertIn('Simon follows football.', text)
        self.assertNotIn('receptionist', text)

    def test_simon_calling_from_his_own_phone(self):
        answer = plan(caller=SIMON, contact=None)
        self.assertEqual((answer['mode'], answer['callerIsOwner']), ('casual', True))
        text = casual_instructions(answer_brief(answer, SIMON), answer, recording=True)
        self.assertIn('"Hey Simon, what\'s up?"', text)
        # Simon turned recording on, so Joe does not tell him the call is recorded.
        self.assertNotIn('recorded', text)
        self.assertNotIn('recorded', opening_cue_for(answer, recording=True))

    def test_others_hear_that_the_call_is_recorded(self):
        answer = plan(caller=STRANGER, called=JOE_LINE, contact=None)
        self.assertIn('recorded', casual_instructions(answer_brief(answer, STRANGER), answer,
                                                      recording=True))


class ContactRelationshipTests(unittest.TestCase):
    def test_relationship_is_kept(self):
        book = ContactBook()
        entry = book.update(JON, {'name': 'Jon Doe', 'relationship': 'landlord'})
        self.assertEqual(entry['relationship'], 'landlord')
        self.assertEqual(book.get(JON)['relationship'], 'landlord')
        with self.assertRaises(ValueError):
            book.update(JON, {'role': 'landlord'})


def tool_call(name, arguments):
    return {'type': 'response.event', 'delegation_id': 'd1', 'event': {
        'type': 'response.output_item.done', 'item': {
            'type': 'function_call', 'call_id': 'fc1', 'name': name,
            'arguments': json.dumps(arguments)}}}


class TransferTests(unittest.TestCase):
    def test_who_can_take_calls_when(self):
        self.assertEqual([p['name'] for p in reachable_staff(plan())], ['Simon Newsome', 'Ana Ruiz'])
        # After hours only the on-call engineer; Joe never puts anyone through.
        self.assertEqual([p['name'] for p in reachable_staff(plan(now=CLOSED))], ['Ana Ruiz'])
        self.assertEqual(reachable_staff(plan(caller=SIMON, contact=None)), [])
        tool = transfer_tool(plan())
        self.assertEqual(tool['parameters']['properties']['staff']['enum'],
                         ['Simon Newsome', 'Ana Ruiz'])
        self.assertIsNone(transfer_tool(plan(caller=SIMON, contact=None)))

    def test_the_receptionist_knows_who_handles_what_but_not_their_numbers(self):
        answer = plan()
        text = receptionist_instructions(answer_brief(answer, JON), answer, contact=JON_CONTACT)
        self.assertIn('- Simon Newsome, owner: callers who ask for Simon, and his landlord Jon Doe', text)
        self.assertNotIn(SIMON, text)
        self.assertNotIn(ANA, text)
        self.assertIn('Never put anyone through to a number the caller gives.', text)
        closed = plan(now=CLOSED)
        text = receptionist_instructions(answer_brief(closed, JON), closed, contact=JON_CONTACT)
        self.assertNotIn('Simon Newsome, owner', text)
        self.assertIn('Ana Ruiz, on-call engineer', text)

    def test_simon_hears_who_is_calling_and_why(self):
        target = {'name': 'Simon Newsome', 'phone': SIMON, 'reason': 'the boiler inspection Thursday.'}
        self.assertEqual(
            transfer_whisper(target, plan(), caller_name='Jon Doe', caller_number=JON),
            "Hi Simon, it is the Newsome Property Services receptionist. Jon Doe, Simon's landlord, "
            'is on the line about the boiler inspection Thursday. Press 1 to talk to them now.')
        self.assertIn('A caller from the number ending in 0 1 3 3 is on the line',
                      transfer_whisper(target, plan(contact=None), caller_number=STRANGER))


def finished_call(**line):
    return {
        'id': 'call-1', 'owner': 'local', 'createdAt': '2026-09-30T18:05:00Z',
        'brief': {'to': JON},
        'line': {'answerwell': 'business', 'answerwellOpen': True,
                 'answerwellContact': {'name': 'Jon Doe', 'relationship': 'landlord'}, **line},
        'result': {'summary': 'Jon wants to confirm the boiler inspection on Thursday.',
                   'actionItems': ['Call Jon back today'],
                   'transcript': [{'speaker': 'them', 'text': 'My card is 4111 1111 1111 1111.'},
                                  {'speaker': 'agent', 'text': "I can't take card details."}]},
    }


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.profile = validate_profile(PROFILE)

    def test_the_text_simon_gets(self):
        record = finished_call(transfer={'to': 'Simon Newsome', 'answered': True})
        self.assertEqual(summary_sms(record, self.profile),
                         'Jon Doe (landlord) called at 2:05 PM. Jon wants to confirm the boiler '
                         'inspection on Thursday. Put through to Simon Newsome. Callback +15555550100')
        missed = finished_call(transfer={'to': 'Simon Newsome', 'answered': False},
                               answerwellOpen=False)
        text = summary_sms(missed, self.profile)
        self.assertTrue(text.startswith('[After hours] Jon Doe (landlord) called'))
        self.assertIn('Tried Simon Newsome, no answer.', text)
        self.assertLessEqual(len(summary_sms(dict(record, result={'summary': 'x' * 900}),
                                             self.profile)), 320)

    def test_card_numbers_never_reach_a_summary(self):
        self.assertEqual(redact('card 4111 1111 1111 1111 ok'), 'card [card ending 1111] ok')
        self.assertEqual(redact('call +15555550100 or 555-555-0100'),
                         'call +15555550100 or 555-555-0100')  # phone numbers are kept
        subject, body = summary_email(finished_call(), self.profile)
        self.assertEqual(subject, 'Call from Jon Doe (landlord)')
        self.assertNotIn('4111 1111', body)
        self.assertIn('them: My card is [card ending 1111].', body)
        self.assertIn('- Call Jon back today', body)

    def test_which_calls_get_one(self):
        self.assertTrue(wants_summary(finished_call(), self.profile))
        self.assertFalse(wants_summary(finished_call(answerwell='casual'), self.profile))
        self.assertFalse(wants_summary({'line': {}}, self.profile))
        quiet = validate_profile(dict(PROFILE, summaries={}))
        self.assertFalse(wants_summary(finished_call(), quiet))


def at(text):
    """A New York wall-clock time as an aware datetime."""
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('America/New_York'))


class BookingTests(unittest.IsolatedAsyncioTestCase):
    def test_free_slots_skip_busy_times_and_short_notice(self):
        profile = validate_profile(PROFILE)
        kind = profile['booking']['types'][0]
        busy = [(at('2026-09-30T16:00'), at('2026-09-30T17:00'))]
        slots = free_slots(profile['hours'], profile['booking'], kind, busy, OPEN)
        # 2 PM Wednesday plus 2 hours' notice is 4 PM, busy till 5: Thursday it is, two a day.
        self.assertEqual(slots, [at('2026-10-01T09:00'), at('2026-10-01T11:00'),
                                 at('2026-10-02T09:00')])
        self.assertEqual(slot_words(slots[0]), 'Thursday, October 1 at 9 AM')
        # The buffer keeps a slot off the end of another appointment.
        busy = [(at('2026-10-01T09:00'), at('2026-10-01T09:30'))]
        thursday = free_slots(profile['hours'], profile['booking'], kind, busy, OPEN,
                              day=at('2026-10-01T00:00').date())
        self.assertEqual(thursday[0], at('2026-10-01T09:45'))
        # No times on a closed day.
        self.assertEqual(free_slots(profile['hours'], profile['booking'], kind, [], OPEN,
                                    day=at('2026-10-03T00:00').date()), [])

    async def test_jon_books_a_viewing(self):
        calendar = FakeCalendar()
        desk = ReceptionDesk(plan(calendar=calendar), call_id='call-1')
        found = await desk.handle('find_slots', {'type': 'Viewing', 'date': ''})
        self.assertEqual(found['slots'][0]['say'], 'Wednesday, September 30 at 4 PM')
        start = found['slots'][0]['start']
        booked = await desk.handle('book_appointment', {'type': 'viewing', 'start': start,
                                                        'name': 'Jon Doe', 'notes': 'Flat 2'})
        self.assertEqual(booked, {'ok': True, 'booked': 'Viewing on Wednesday, September 30 at 4 PM'})
        event = calendar.events['ev1']
        self.assertEqual((event['title'], event['phone']), ('Viewing: Jon Doe', JON))
        self.assertIn('Notes: Flat 2', event['description'])
        # The same time again is taken now; times outside hours are refused.
        again = await desk.handle('book_appointment', {'type': 'Viewing', 'start': start,
                                                       'name': 'Someone', 'notes': ''})
        self.assertFalse(again['ok'])
        late = await desk.handle('book_appointment', {'type': 'Viewing',
                                                      'start': '2026-10-01T18:00', 'name': 'X',
                                                      'notes': ''})
        self.assertFalse(late['ok'])
        self.assertEqual(desk.booked[0]['action'], 'booked')

    async def test_callers_only_reach_their_own_appointments(self):
        calendar = FakeCalendar()
        await calendar.book(start=at('2026-10-01T10:00'), end=at('2026-10-01T10:30'),
                            title='Viewing: Jon Doe', description='', phone=JON, call_id='c0')
        await calendar.book(start=at('2026-10-01T13:00'), end=at('2026-10-01T13:30'),
                            title='Viewing: Someone else', description='', phone=STRANGER,
                            call_id='c0')
        desk = ReceptionDesk(plan(calendar=calendar), call_id='call-2')
        # Without my_appointments first, no ref works, not even a real event id.
        self.assertFalse((await desk.handle('cancel_appointment', {'ref': 'ev2'}))['ok'])
        mine = await desk.handle('my_appointments', {})
        self.assertEqual(mine['appointments'], [
            {'ref': 'A1', 'what': 'Viewing: Jon Doe', 'when': 'Thursday, October 1 at 10 AM'}])
        moved = await desk.handle('move_appointment', {'ref': 'A1', 'start': '2026-10-01T10:15'})
        self.assertEqual(moved, {'ok': True, 'moved': 'Viewing: Jon Doe to Thursday, October 1 at 10:15 AM'})
        canceled = await desk.handle('cancel_appointment', {'ref': 'a1'})
        self.assertTrue(canceled['ok'])
        self.assertEqual(list(calendar.events), ['ev2'])  # the other caller's is untouched
        # A withheld number cannot look up or change anything.
        withheld = ReceptionDesk(plan(caller='anonymous', contact=None, calendar=calendar),
                                 call_id='call-3')
        self.assertFalse((await withheld.handle('my_appointments', {}))['ok'])
        self.assertNotIn('my_appointments',
                         [t['name'] for t in desk_tools(plan(caller='anonymous', contact=None,
                                                             calendar=calendar))])

    async def test_no_booking_after_hours_unless_the_profile_says_so(self):
        closed = plan(now=CLOSED, calendar=FakeCalendar())
        self.assertFalse(can_book(closed))
        self.assertEqual(desk_tools(closed), [])
        result = await ReceptionDesk(closed, call_id='c').handle('find_slots', {'type': 'Viewing', 'date': ''})
        self.assertFalse(result['ok'])
        self.assertIn('you cannot book right now', receptionist_instructions(
            answer_brief(closed, JON), closed))
        books = plan(now=CLOSED, calendar=FakeCalendar(), profile=dict(PROFILE, afterHours='book'))
        self.assertTrue(can_book(books))
        # No calendar connected: no booking, just messages.
        self.assertFalse(can_book(plan(calendar=None)))

    async def test_payment_links_are_texted_to_the_caller(self):
        texts = []
        answer = plan(texts=texts)
        text = receptionist_instructions(answer_brief(answer, JON), answer)
        self.assertIn('text them a secure payment link (Boiler service deposit)', text)
        self.assertIn('never ask for, repeat, or note card numbers', text)
        desk = ReceptionDesk(answer, call_id='c')
        sent = await desk.handle('send_payment_link', {'link': 'Boiler service deposit'})
        self.assertTrue(sent['ok'])
        self.assertEqual(texts, [(JON, 'Newsome Property Services: here is your secure payment '
                                       'link for Boiler service deposit: '
                                       'https://buy.stripe.com/test_deposit')])
        self.assertFalse((await desk.handle('send_payment_link', {'link': 'https://evil'}))['ok'])
        # Nowhere to text a withheld number.
        self.assertFalse(can_send_links(plan(caller='anonymous', contact=None, texts=[])))

    def test_the_summary_says_what_was_booked(self):
        record = finished_call(appointments=[{'action': 'booked', 'type': 'Viewing',
                                              'start': '2026-10-01T09:00:00-04:00'}])
        self.assertIn('Booked Viewing, Thursday, October 1 at 9 AM.',
                      summary_sms(record, validate_profile(PROFILE)))


class GoogleCalendarTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests(self):
        sent = []

        async def request(method, url, headers, body):
            sent.append((method, url, headers, body))
            if url.startswith('https://oauth2.googleapis.com/token'):
                return 200, {'access_token': 'tok', 'expires_in': 3600}
            if url.endswith('/freeBusy'):
                return 200, {'calendars': {'primary': {'busy': [
                    {'start': '2026-10-01T13:00:00Z', 'end': '2026-10-01T14:00:00Z'}]}}}
            if method == 'POST':
                return 200, {'id': 'ev9'}
            return 200, {'items': [{'id': 'ev9', 'summary': 'Viewing: Jon Doe',
                                    'start': {'dateTime': '2026-10-01T13:00:00Z'},
                                    'end': {'dateTime': '2026-10-01T13:30:00Z'}}]}
        calendar = GoogleCalendar(client_id='id', client_secret='secret', refresh_token='refresh',
                                  request=request)
        busy = await calendar.busy(OPEN, OPEN)
        self.assertEqual(busy[0][0], datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc))
        await calendar.book(start=at('2026-10-01T09:00'), end=at('2026-10-01T09:30'),
                            title='Viewing: Jon Doe', description='d', phone=JON, call_id='c1')
        method, url, headers, body = sent[-1]
        self.assertEqual(url, 'https://www.googleapis.com/calendar/v3/calendars/primary/events')
        self.assertEqual(headers['Authorization'], 'Bearer tok')
        payload = json.loads(body)
        self.assertEqual(payload['start'], {'dateTime': '2026-10-01T13:00:00Z'})
        self.assertEqual(payload['extendedProperties']['private']['answerwellPhone'], JON)
        mine = await calendar.bookings_for(JON, OPEN)
        self.assertIn('privateExtendedProperty=answerwellPhone%3D%2B15555550100', sent[-1][1])
        self.assertEqual(mine[0]['id'], 'ev9')
        # One token for all of it.
        self.assertEqual(sum(1 for item in sent if 'oauth2' in item[1]), 1)


class AnswerwellGatewayTests(unittest.IsolatedAsyncioTestCase):
    """A call through the gateway: the profile picks the mode, the saved contact names Jon."""

    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.h.env.update(SMITLINE_ACCEPT_INBOUND='1', **ENV)
        self.profile = validate_profile(PROFILE)
        self.h.hooks.answerwell_profile = lambda owner: self.profile
        self.book = ContactBook()
        self.book.update(JON, {'name': 'Jon Doe', 'relationship': 'landlord'})
        self.h.hooks.contact_book = lambda owner: self.book
        self.texts, self.emails = self.setup_delivery()  # nothing is ever really sent
        self.calendar = FakeCalendar()
        self.h.hooks.answerwell_calendar = lambda owner, profile: self.calendar
        app = create_gateway_app(self.h.line, self.h.service, current_url=lambda: PUBLIC)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, caller, called=BUSINESS_LINE):
        params = {'CallSid': 'CA9', 'From': caller, 'To': called}
        signature = compute_signature('tw-secret', PUBLIC + '/twilio/inbound', params)
        response = await self.client.post('/twilio/inbound', data=params,
                                          headers={'X-Twilio-Signature': signature})
        self.assertIn('<Stream', await response.text())
        record = self.h.service.list(owner='local')[0]
        await until(lambda: self.h.line.session(record['id']) is not None)
        return record, self.h.line.session(record['id'])

    async def test_jon_doe_calls_the_business_and_the_call_is_recorded(self):
        self.h.env['SMITLINE_RECORD_CALLS'] = '1'
        record, session = await self.call(JON)
        self.assertEqual(record['brief']['onBehalfOf'], 'Newsome Property Services')
        self.assertEqual(session.plan['mode'], 'business')
        self.assertTrue(session.recording)
        instructions = session.config()['instructions']
        self.assertIn("The caller is Jon Doe, Simon's landlord", instructions)
        self.assertIn("this is Newsome Property Services's AI assistant", instructions)
        self.assertIn('the call is recorded', instructions)

    async def test_without_a_profile_calls_still_take_messages_unrecorded(self):
        self.h.env['SMITLINE_RECORD_CALLS'] = '1'
        self.h.hooks.answerwell_profile = lambda owner: None
        record, session = await self.call(JON)
        self.assertIsNone(session.plan)
        self.assertFalse(session.recording)
        self.assertIn('take a clear message', record['brief']['objective'])

    async def test_a_call_to_joes_number_gets_joe(self):
        record, session = await self.call(STRANGER, called=JOE_LINE)
        self.assertEqual(session.plan['mode'], 'casual')
        self.assertEqual(record['brief']['onBehalfOf'], 'Simon')
        self.assertIn('"Hey, it\'s Joe. What\'s up?"', session.config()['instructions'])

    async def test_a_broken_profile_falls_back_to_taking_messages(self):
        def broken(owner):
            raise ProfileUnreadable('answerwell.json: unknown fields')
        self.h.hooks.answerwell_profile = broken
        record, session = await self.call(JON)
        self.assertIsNone(session.plan)
        self.assertIn('take a clear message', record['brief']['objective'])


    async def connect(self, record, session):
        ws = FakeTwilioSocket()
        self.assertIs(self.h.line.claim(record['id'], session.token), session)
        task = asyncio.create_task(session.run(ws, {'streamSid': 'MZ1', 'callSid': 'CA9'}))
        await until(lambda: FakeLive.instances and FakeLive.instances[-1] is session.live)
        live = session.live
        live.push({'type': 'session.started', 'session': {}})
        return ws, live, task

    def setup_delivery(self):
        texts, emails = [], []

        class Texter:
            def __init__(self, creds):
                pass

            async def send_message(self, **kwargs):
                texts.append(kwargs)
        self.h.hooks.sms_client_factory = Texter
        self.h.hooks.email_sender = emails.append
        self.h.env.update(SMITLINE_SMTP_HOST='smtp.example.com', SMITLINE_SMTP_FROM='aw@example.com')
        return texts, emails

    async def test_jon_doe_is_put_through_to_simon_and_simon_gets_a_text(self):
        texts, emails = self.texts, self.emails
        record, session = await self.call(JON)
        ws, live, task = await self.connect(record, session)
        tools = live.config['delegation']['responses']['tools']
        self.assertIn('transfer_call', [tool.get('name') for tool in tools])
        live.push(tool_call('transfer_call', {'staff': 'Simon Newsome',
                                              'reason': 'the boiler inspection Thursday'}))
        await until(lambda: any(call.get('to') == SIMON for call in self.h.twilio.created))
        ring = next(call for call in self.h.twilio.created if call.get('to') == SIMON)
        self.assertIn("Hi Simon, it is the Newsome Property Services receptionist. Jon Doe, "
                      "Simon's landlord, is on the line about the boiler inspection Thursday.",
                      ring['twiml'])
        await until(lambda: live.outputs)
        self.assertIn('"ringing": true', live.outputs[0][1])
        await until(lambda: any('getting Simon on the line' in text for _k, text in live.appends))
        # Simon presses 1 and talks with Jon, then hangs up.
        self.h.line.owner_answer(record['id'], {'Digits': '1'}, PUBLIC)
        owner_ws = FakeTwilioSocket()
        owner_task = asyncio.create_task(session.run_owner_leg(owner_ws, {'streamSid': 'MZ9'}))
        await until(lambda: session._owner_on_line())
        owner_ws.push({'event': 'stop'})
        await asyncio.wait_for(owner_task, 3)
        await until(lambda: len(FakeLive.instances) == 2)
        self.assertIn('Simon took this call',
                      FakeLive.instances[-1].config['input'][-1]['content'][0]['text'])
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['line']['transfer'], {'to': 'Simon Newsome', 'answered': True})
        await until(lambda: texts and emails)
        self.assertEqual(texts[0]['to'], SIMON)
        self.assertIn('Jon Doe (landlord) called', texts[0]['body'])
        self.assertIn('Put through to Simon Newsome.', texts[0]['body'])
        self.assertIn("I'll take a message for you.", ring['twiml'])
        self.assertEqual(emails[0]['To'], 'office@example.com')
        sent = [e['data'] for e in self.h.service.events(record['id']) if e['type'] == 'call.summary_sent']
        self.assertEqual(sent, [{'sms': 1, 'email': 1}])

    async def test_a_name_outside_the_directory_is_refused(self):
        record, session = await self.call(JON)
        ws, live, task = await self.connect(record, session)
        live.push(tool_call('transfer_call', {'staff': '+15555559999', 'reason': 'x'}))
        await until(lambda: live.outputs)
        self.assertIn('cannot take calls now', str(live.outputs[0][1]))
        self.assertFalse(any(call.get('to') == '+15555559999' for call in self.h.twilio.created))
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)

    async def test_simon_not_answering_means_a_message(self):
        record, session = await self.call(JON)
        ws, live, task = await self.connect(record, session)
        live.push(tool_call('transfer_call', {'staff': 'Simon Newsome', 'reason': 'rent'}))
        await until(lambda: any(call.get('to') == SIMON for call in self.h.twilio.created))
        session.on_owner_status({'CallStatus': 'no-answer'})
        await until(lambda: any("Simon can't come to the phone right now" in text
                                for _k, text in live.appends))
        self.assertTrue(any('offer to take a message' in text for _k, text in live.appends))
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['line']['transfer'], {'to': 'Simon Newsome', 'answered': False})


    async def test_jon_books_a_viewing_and_gets_the_payment_link(self):
        record, session = await self.call(JON)
        ws, live, task = await self.connect(record, session)
        names = [tool.get('name') for tool in live.config['delegation']['responses']['tools']]
        for name in ('find_slots', 'book_appointment', 'my_appointments', 'send_payment_link'):
            self.assertIn(name, names)
        live.push(tool_call('find_slots', {'type': 'Viewing', 'date': '2026-10-01'}))
        await until(lambda: live.outputs)
        found = json.loads(live.outputs[-1][1])
        self.assertEqual(found['slots'][0]['say'], 'Thursday, October 1 at 9 AM')
        live.push(tool_call('book_appointment', {'type': 'Viewing', 'start': found['slots'][0]['start'],
                                                 'name': 'Jon Doe', 'notes': ''}))
        await until(lambda: len(live.outputs) == 2)
        self.assertIn('"ok": true', live.outputs[-1][1])
        live.push(tool_call('send_payment_link', {'link': 'Boiler service deposit'}))
        await until(lambda: len(live.outputs) == 3)
        self.assertEqual(self.texts[0]['to'], JON)
        self.assertIn('https://buy.stripe.com/test_deposit', self.texts[0]['body'])
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        await self.h.service.wait(record['id'], timeout=5, owner='local')
        await until(lambda: len(self.texts) == 2)
        self.assertEqual(self.texts[1]['to'], SIMON)
        self.assertIn('Booked Viewing, Thursday, October 1 at 9 AM.', self.texts[1]['body'])


if __name__ == '__main__':
    unittest.main()
