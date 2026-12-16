"""Answerwell: business hours, the profile, choosing a mode, and what each mode's voice is told.

The reference caller is Jon Doe, Simon's landlord, on the fake number +1 555 555 0100: a saved
contact the receptionist greets by name and knows the relationship of. Nobody is phoned.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from answerwell import (ProfileUnreadable, answer_brief, casual_instructions, choose_mode,
                        disclosure_greeting, load_profile, opening_cue_for, plan_call,
                        receptionist_instructions, validate_profile)
from business_hours import hours_words, is_open, next_open, validate_hours, when_words
from contacts import ContactBook
from phone_gateway import create_gateway_app
from test_phone import PUBLIC, FakeLive, PhoneHarness, compute_signature, until

JON = '+15555550100'
SIMON = '+15555550111'
BUSINESS_LINE = '+15005550006'  # the harness's Twilio number
JOE_LINE = '+15555550122'
STRANGER = '+15555550133'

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
    'casual': {'numbers': [JOE_LINE], 'notes': 'Simon follows football.'},
}

ENV = {'SMITLINE_OWNER_NAME': 'Simon', 'SMITLINE_OWNER_PHONE': SIMON}

# Wednesday 2026-09-30, 2 PM in New York (the phone harness's clock).
OPEN = datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc)
# Wednesday 2026-09-30, 8 PM in New York.
CLOSED = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)

JON_CONTACT = {'name': 'Jon Doe', 'relationship': 'landlord',
               'notes': "Simon's landlord. Put through to Simon during hours."}


def plan(caller=JON, called=BUSINESS_LINE, now=OPEN, contact=JON_CONTACT, profile=None):
    checked = validate_profile(profile or PROFILE)
    result = plan_call(checked, called=called, caller=caller, owner_phone=SIMON,
                       owner_name='Simon', now=now)
    result['contact'] = contact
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
        for bad in (dict(PROFILE, staff=[]),
                    dict(PROFILE, defaultMode='robot'),
                    dict(PROFILE, afterHours='book'),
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


if __name__ == '__main__':
    unittest.main()
