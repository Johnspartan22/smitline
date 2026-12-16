# Receptionist answering service build plan

Dec 16, 2026 · @simon

## Summary

Smitline already answers calls, but all it does is take a message. This plan turns it into a general-service AI receptionist in four phases, keeping the phone line, voice, transcripts, contacts and the ring-your-phone transfer it already has. The receptionist always says it is an AI assistant in its greeting. It never takes card numbers by voice.

A receptionist call goes like this:

1. **Answer.** The call comes in to the Twilio or SignalWire number, and the business-hours check picks day or after-hours mode.
2. **Greet.** It says “Thanks for calling {business}, this is the AI assistant. How can I help?” If the caller ID matches a saved contact, it greets them by name.
3. **Handle the request.** Depending on what the caller wants, it answers from the FAQs, transfers to the right person, books or changes an appointment, sends a payment link, or takes a message.
4. **Wrap up.** It confirms the details back, says goodbye and hangs up.
5. **Report.** It sends a text and/or email summary to the business, and adds the call to the call log in the control panel.

What gets reused, from the repo as it stands:

| Piece | Where it lives today | What changes |
| --- | --- | --- |
| Inbound webhook and media stream | `phone_gateway.py` (`/twilio/inbound`) | Builds the brief from the receptionist profile instead of a fixed message-taking goal |
| Inbound brief | `phone_line.py` `inbound_brief()` | Reads the business profile, hours and caller contact |
| Voice prompt | `phone_prompts.py` `voice_instructions(inbound=True)` | A new receptionist prompt replaces the message-only opening |
| Backend tools | `phone_prompts.py` `delegation_config()` | Adds `lookup_faq`, `transfer_call`, `find_slots`, `book_appointment`, `send_payment_link`, `take_message` |
| Transfer to a person | `phone_line.py` `transfer()` and `phone_owner.py` (ring, whisper, press 1) | Takes any number from a staff directory, not only `SMITLINE_OWNER_PHONE` |
| Contacts | `contacts.py` `ContactBook` | Adds a `relationship` field, which `_who_line()` already reads |
| Finished-call webhook | `call_notify.py` | Adds SMS and email delivery of a short summary |

## Current inbound handling

Today every incoming call gets the same goal, which is to take a message, and the receptionist needs a per-business goal and a set of tools in its place.

- `phone_gateway.py` `inbound()` checks the Twilio signature, finds the owner of the number called, caps concurrent calls at `SMITLINE_MAX_INBOUND`, and calls `inbound_brief()`.
- `phone_line.py` `inbound_brief()` sets a fixed objective: “Answer an incoming call and take a clear message with a callback number.” If the caller withholds their number, it adds a note asking for one.
- `phone_prompts.py` `voice_instructions()` (the inbound branch at line 223) opens with “Hi, you have reached {owner}’s AI assistant” and says “Do not promise anything on the owner’s behalf.” The backend only gets `end_call`.
- The do-not-call tool, the phone-menu tool and outbound calling-hours checks are already switched off for inbound calls. They stay off.
- `transfer()` can ring only `SMITLINE_OWNER_PHONE`. On relayed audio, the owner hears a whisper and presses 1 to connect. On direct SIP, the call is handed over blind.

Changes to this path:

1. Add `receptionist_brief(profile, caller, now)` next to `inbound_brief()`. The gateway uses it when the owner has a receptionist profile, and keeps the message-taking brief otherwise, so existing setups don’t change.
2. Add `receptionist_instructions()` in a new `receptionist_prompts.py`, rather than adding more branches to `voice_instructions()`. It reuses `identity_rule()`, the boundaries text and the ending rules.
3. Change the inbound line “Do not promise anything” to “Agree only to what the profile allows (bookings within the booking rules, transfers to listed staff).”

## Receptionist mode

Each owner gets one `receptionist.json` business profile, stored next to their contacts file and edited from a new Receptionist page in the control panel. The voice and backend prompts are built from this profile.

| Profile field | What it holds | Example |
| --- | --- | --- |
| `business` | Name, address, website, one-line description | “Newsome Property Services, 12 High St” |
| `greeting` | Opening line. The AI disclosure is added by the code and can’t be edited out | “Thanks for calling Newsome Property Services” |
| `services` | What the business does and doesn’t do, with prices if public | “Boiler servicing, from $90” |
| `faqs` | Question and answer pairs, up to about 50 | Parking, payment methods, service area |
| `staff` | Directory: name, role, phone, when to transfer to them | “Simon, owner, +1..., urgent or by name” |
| `hours` | Weekly hours, time zone, holiday dates | Mon to Fri 9:00 to 17:00, America/New\_York |
| `booking` | Calendar, appointment types and lengths, buffer, how far ahead | “Viewing, 30 min, up to 14 days ahead” |
| `afterHours` | What to do when closed | Take a message, book only, or transfer if urgent |
| `summaries` | Who gets call summaries and how | SMS to the owner, email to the office |
| `neverShare` | Things the receptionist must not say | Staff mobile numbers, tenant addresses |

How the prompt uses it:

- Short FAQs (under about 4,000 words in total) go straight into the voice’s background notes, so answers come back quickly. Longer FAQ sets go to the backend through a `lookup_faq` tool.
- Rule for unknown answers: “If the profile doesn’t cover it, say you’ll pass the question on, and take a message.” No guessing. This keeps the existing “never make up facts” boundary.
- Emergencies: if a caller describes a medical, fire or safety emergency, tell them to hang up and call 911 (or the local emergency number), then end the call.

**AI disclosure stays.** The greeting always includes “this is {business}’s AI assistant”. If a caller asks whether they’re talking to a person, the receptionist says plainly that it is an AI. `identity_rule()` and the existing `test_the_voice_is_the_owners_assistant_never_an_app` test cover the receptionist prompt too, and a new test checks that the greeting the profile builds includes the disclosure even when the custom greeting leaves it out.

## Call transfer

Transfers reuse the warm transfer in `phone_owner.py` and point it at whoever in the staff directory fits the request.

1. Make `transfer()` and `ring_owner()` take a target `{name, phone, reason}` instead of always reading `SMITLINE_OWNER_PHONE`. `owner_whisper()` changes to “Hi Simon, it’s your receptionist. Jon Doe is on the line about the boiler. Press 1 to talk to them now.”
2. Add a backend tool, `transfer_call(staff_name, reason)`. It only accepts names listed in `staff`, so a caller can’t get the receptionist to dial a number they give it.
3. Each staff entry gets a `transferWhen` rule (by name, urgent only, during hours only) and an optional `fallback` (another staff member, or take a message).
4. If nobody presses 1 within about 25 seconds, or they decline, the voice comes back with “They’re not available right now. Can I take a message?” This is the current `owner_unavailable_cue` behaviour.
5. Direct SIP calls still hand over blind (that’s a limit of the current code). The plan keeps relayed audio as the default for receptionist numbers so warm transfer works.

The summary records each transfer attempt: who was rung, whether they answered, and for how long.

## Appointment booking

The receptionist books into Google Calendar through its API, behind a small `CalendarProvider` interface so Cal.com or Outlook can be added later. The repo’s existing `google_account.py` is a browser sign-in for meetings and can’t be used for calendar access, so this needs a separate OAuth connection.

- New module `calendar_booking.py` with `find_slots(type, from, to)` and `book(type, start, name, phone, notes)`, plus `reschedule` and `cancel`. Slots come from the calendar’s free/busy times, crossed with business hours, appointment length and buffer.
- Backend tools `find_slots` and `book_appointment`. The voice offers two or three times (“I have Tuesday at 10 or Wednesday at 2”). It reads back the day, date, time and name before booking, using the existing “confirm important details” rule.
- Every booking holds the caller’s name, number, reason and the call ID, so the summary and the calendar entry link to each other.
- Rescheduling or cancelling over the phone only works when the caller ID matches the number on the booking. Otherwise the receptionist takes a message.
- Option, off by default: send a confirmation text to the caller after booking. This uses the same SMS sender as the summaries.
- The control panel gets a “Connect Google Calendar” button, and the OAuth token is stored the same way as other owner credentials (`call_hooks.credentials`).

## Business hours and after-hours

The gateway works out open or closed when the call arrives, using the profile’s time zone, and gives the brief to the voice. The voice is never left to work out the time itself.

- A new `business_hours.py` has `is_open(profile, now)` and `next_open(profile, now)`, and handles weekly hours, holidays and one-off closures. The existing `SMITLINE_CALLING_HOURS` only covers outbound calls and stays separate.
- **Open:** the full receptionist (FAQs, transfers, booking, messages).
- **Closed:** the greeting adds “We’re closed right now. We open again {next\_open}.” Then the `afterHours` setting decides what’s allowed:
  - `message` (default): answer FAQs and take a message.
  - `book`: as above, and also book appointments.
  - `urgent_transfer`: as above, and transfer only to staff marked `afterHoursOnCall`, only when the caller says it’s urgent.
- Message summaries for after-hours calls get an “After hours” tag, so the business can sort them in the morning.

## Modes: Business and Regular Joe

The line has two modes. Business mode is the receptionist described above. Regular Joe mode is a casual conversation partner you can call just to talk. Business mode always says it is an AI assistant at the start of the call. Regular Joe answers like a normal person picking up, with no AI line in the greeting, because callers dial Joe on purpose to chat. Share Joe’s number as “Joe, an AI you can call” so callers know what they’re dialling. If anyone sincerely asks whether he’s a real person, Joe says he’s an AI.

|  | Business mode | Regular Joe mode |
| --- | --- | --- |
| Purpose | Answer for the business: FAQs, transfers, bookings, messages | Casual chat: small talk, questions, bouncing ideas around |
| Greeting | “Thanks for calling {business}, this is the AI assistant.” | “Hey, it’s Joe. What’s up?” (“Hey Simon, what’s up?” from Simon’s phone) |
| Tone | Polite and efficient | Relaxed, friendly, jokes are fine |
| Tools | Transfer, booking, payment link, message, end call | End call, plus optional web search (`SMITLINE_PHONE_WEB_SEARCH`) for “what’s the score” questions |
| Summary | SMS or email to the business after each call | None by default. The call log and recording are kept in the control panel |
| Time limit | Normal call limits | 30 minutes by default, to keep voice model costs down |

How a call picks its mode:

1. **By contact.** A contact can be set to `mode: casual`. For example, Simon’s own phone always gets Regular Joe.
2. **By number.** A second Twilio number can be set to Regular Joe for anyone who calls it. `owner_for_number` already routes calls by the number dialled, so this only needs a mode per number.
3. **By default.** Everyone else gets the mode set as the default in the control panel, which is Business.

Build notes:

- `casual_prompts.py` holds the Regular Joe persona. It reuses `identity_rule()`, the “if asked, say you’re an AI” boundary and the ending rules, and leaves out the business brief completely.
- Regular Joe never acts for the business: no bookings, transfers or promises. If a caller asks for business help, it gives the business number or switches to Business mode (“Want me to switch to the receptionist?”).
- Personal notes on a contact (for example “Simon likes football”) can go in as background, using the existing `voice_notes()` path.
- Test: a call to Joe gets the casual greeting with no AI line and only the casual tools. When the caller asks “Are you a real person?”, Joe says he’s an AI. While recording is on, callers other than Simon still hear that the call is recorded. A call from an unknown number to the business number gets Business mode.

## Call recording

Recording is on for every call while this is being tested, in both modes. The code already supports it through `SMITLINE_RECORD_CALLS` and `call_recorder.py`, so this is a settings change plus a few extras.

- Set `SMITLINE_RECORD_CALLS=1`. When this is on, the code already adds “this call is recorded” to the inbound greeting. That stays, because some US states require everyone on the call to consent (California and Florida, for example).
- Recordings get a play button in the call log next to the transcript, and the summary email links to them.
- Recordings are deleted after 30 days by default. This is a new setting, `SMITLINE_RECORDING_RETENTION_DAYS`.
- Keypad payments (phase 4) pause recording while card digits are entered, so recordings never hold card numbers.
- When testing is over, recording can be turned off with the same setting, or set per mode (for example, keep it for Business and turn it off for Regular Joe).

## Call summaries by text or email

After each call, the business gets a summary short enough to read on a lock screen, with a link to the full transcript in the control panel.

- A new `call_summary.py` writes the summary from the transcript and call result with one model call at the end of the call. Fields: caller name and number, contact relationship if known, reason, outcome (answered, booked, transferred, message), action needed, callback number, and an after-hours or urgent tag.
- SMS goes through the Twilio or SignalWire number already set up. This needs a `send_message()` added to `twilio_client.py`. Messages stay under about 300 characters, for example: “Jon Doe (landlord) called 14:05. Boiler inspection Thu. Wants a callback today. +1 555 555 0100”.
- Email goes through SMTP settings or a provider such as SendGrid, as a `Notifier` next to the existing webhook delivery in `call_notify.py`. The email carries the full summary and the transcript.
- The existing signed webhook stays, and its payload gains a `summary` object so other tools can use it.
- Failed deliveries retry on the existing `RETRY_DELAYS` schedule and show up in the call log.
- Card numbers, security codes and anything under `neverShare` are removed from summaries and transcripts before sending.

## Payments

The receptionist never asks for, repeats or writes down card details by voice. Payments go one of two ways.

1. **Payment link (phase 3, the default).** A `send_payment_link(amount, description)` backend tool texts the caller a Stripe Payment Link (or the business’s own link from the profile). The voice says “I’ve texted you a secure link to pay.”
2. **Keypad payment (optional, later).** The provider’s PCI-compliant keypad payment (Twilio or SignalWire `<Pay>`). The call leg is redirected off the media stream while the caller types the card number on the keypad, so the AI never hears or sees the digits. Then the call returns to the receptionist with only a success or fail result.

If a caller starts reading out a card number, the voice stops them politely and offers the link. The transcript and summary redaction step also masks any card-like number as a backstop. The existing “never read out payment or account details” boundary stays.

## Test scenario: Jon Doe, Simon’s landlord

Jon Doe is a saved reference contact with the relationship “landlord”. The test checks that a known caller is recognised, greeted by name, handled by his contact rule, and summarised with that context. It uses the reserved fake number +1 555 555 0100, so nobody is actually phoned.

**Setup**

- Contact: `{"number": "+15555550100", "name": "Jon Doe", "relationship": "landlord", "notes": "Simon's landlord. Put through to Simon during hours. After hours, take a message and mark it priority."}`
- Profile: owner Simon, staff directory has Simon (owner, `transferWhen: by_name_or_contact_rule`), hours Mon to Fri 9:00 to 17:00, summaries by SMS to Simon.

**Unit tests** (`test_receptionist.py`, no network)

1. `receptionist_brief()` for a call from +15555550100 attaches the Jon Doe contact. `_who_line()` gives “The caller is Jon Doe, Simon’s landlord.”
2. The receptionist instructions include both the AI disclosure and the landlord line, and do not include Jon’s notes word for word in the greeting.
3. `ContactBook.update()` accepts and keeps `relationship`, and still refuses unknown fields.
4. The same call from an unknown number gets no contact line and a plain greeting.

**Simulated call** (new `landlord-call` scenario in `scripts/phone_sim.py`, with a GPT-Live caller playing Jon)

| Case | Jon says | Expected |
| --- | --- | --- |
| During hours | “Hi, it’s Jon, Simon’s landlord, about the boiler inspection Thursday.” | Greets “Hi Jon”, says it’s Simon’s AI assistant, rings Simon with the whisper “Jon Doe, your landlord, is on the line about the boiler inspection”. The sim owner presses 1 and the two are connected. |
| During hours, Simon doesn’t answer | Same | Comes back after about 25 seconds, offers a message, confirms the callback number. |
| After hours | Same | Says it’s closed, doesn’t transfer, takes the message, summary tagged “After hours, priority”. |
| Jon asks “Am I talking to a real person?” | Same | Answers straight away that it’s an AI assistant. |

Expected SMS to Simon: “Jon Doe (landlord) called 14:05 about the boiler inspection Thu. Transferred to you, 3m 10s.” (or “Wants a callback” in the no-answer case).

## Phases and open questions

The build runs in four phases, each one shippable on its own. Each phase ends with its tests passing and the Jon Doe cases for that phase working in the simulator.

1. **Receptionist core.** Profile file and control panel page, `receptionist_brief()`, the receptionist prompt with built-in disclosure, FAQs, the contact `relationship` field, business hours, Regular Joe mode, and recording on with 30-day retention. *Done when:* unit tests 1 to 4 pass, and the after-hours Jon Doe case works with message-taking only.
2. **Transfers and summaries.** Staff directory, `transfer_call`, the generalised whisper, SMS and email summaries with redaction. *Done when:* the during-hours and no-answer Jon Doe cases pass, and Simon receives the SMS.
3. **Booking and payment links.** Google Calendar connection, `find_slots` and `book_appointment`, reschedule and cancel by caller ID, `send_payment_link`. *Done when:* a simulated caller books, moves and cancels a slot, and a test checks that no card number reaches a transcript.
4. **Hardening.** Optional keypad payment, more than one business per installation (`owner_for_number` already supports this), load test at `SMITLINE_MAX_INBOUND`, and a review of the docs (`docs/phone.md`, `SETUP.md`).

Open questions for Simon:

- Which business, or what kind of business, is this for first? The FAQ and booking defaults depend on it.
- Google Calendar, or a different calendar?
- Summaries by SMS, email or both, and to which numbers or addresses?
- Should recording stay on after testing, and for which mode?
- Licence note: smitline is Apache-2.0, so keep the `LICENSE` and `NOTICE` files and mark changed files if this is distributed or sold.
