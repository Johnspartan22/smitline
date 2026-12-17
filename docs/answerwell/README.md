# Answerwell

Answerwell is a separate product built on smitline, developed on the `answerwell` branch.
`main` stays the standard smitline app.

Answerwell answers incoming calls in two modes:

- **Business mode**: an AI receptionist for a business. It greets callers with the business's
  greeting and says it is the business's AI assistant, answers from the business's details,
  services, hours and FAQs, says when the business is closed and when it opens again, and takes
  a clear message for anything else. It never takes card details by voice.
- **Regular Joe mode**: a relaxed person to chat with. He picks up like anyone answering their
  phone ("Hey, it's Joe. What's up?"), has no business tools, and never claims to be human when
  someone sincerely asks.

See [build-plan.md](build-plan.md) for the full plan, phases and tests.

## Set up

1. Set up smitline's phone line as in [docs/phone.md](../phone.md), with incoming calls on:
   `SMITLINE_ACCEPT_INBOUND=1`.
2. Set `SMITLINE_OWNER_NAME` and `SMITLINE_OWNER_PHONE` (your own phone: calls from it get Joe).
3. While testing, record every call: `SMITLINE_RECORD_CALLS=1`. Callers hear that the call is
   recorded, except you calling from your own phone.
4. Copy [answerwell.example.json](answerwell.example.json) to `.smitline/answerwell.json` (next to
   `.env` and `profile.json`) and fill it in. Without this file, incoming calls are answered as
   in standard smitline: by taking a message. A file with a mistake in it is not used, and the
   gateway logs why.
5. For emailed summaries, set `SMITLINE_SMTP_HOST`, `SMITLINE_SMTP_FROM`, and if your server
   needs them `SMITLINE_SMTP_PORT` (587 with STARTTLS by default, or 465),
   `SMITLINE_SMTP_USERNAME` and `SMITLINE_SMTP_PASSWORD`. Texts go out from your phone number.
6. For booking, connect Google Calendar: create an OAuth client in Google Cloud with the Calendar
   API on, grant it the `https://www.googleapis.com/auth/calendar` scope once (for example with
   Google's OAuth Playground), and set `SMITLINE_GOOGLE_CLIENT_ID`,
   `SMITLINE_GOOGLE_CLIENT_SECRET` and `SMITLINE_GOOGLE_REFRESH_TOKEN`. Without them the
   receptionist takes booking requests as messages.
7. On the Contacts page, give people a name and a relationship (Jon Doe, landlord): the
   receptionist greets them by first name, knowing who they are to you.

## The profile

| Field | What it holds |
| --- | --- |
| `defaultMode` | `business` (default) or `casual` |
| `business` | `name` (required in business mode), `description`, `address`, `website`, `phone` |
| `greeting` | The opening line. ", this is {business}'s AI assistant. How can I help?" is always added |
| `services` | What the business offers, up to 40 lines |
| `faqs` | Up to 50 `{"q", "a"}` pairs |
| `hours` | `timeZone`, `weekly` (`mon` to `sun`, each a list of `["HH:MM", "HH:MM"]`), `closed` dates |
| `afterHours` | `message` (default), or `book` to also book appointments while closed |
| `mayAgreeTo` | What the receptionist may agree to on the business's behalf |
| `neverShare` | What it must never say |
| `staff` | Who calls can be put through to: `name`, `role`, `phone`, `handles` (what to send them), `duringHoursOnly` (default true; false for on-call people) |
| `booking` | `calendarId` (default `primary`), `types` (`name`, `minutes`, `description`), `bufferMinutes`, `daysAhead`, `minNoticeHours` |
| `payments` | `links`: `name`, `url` (https, such as a Stripe Payment Link), `description` |
| `summaries` | `sms` numbers and `email` addresses that get a summary after each call, and `modes` (default `["business"]`) |
| `casual` | Joe: `name`, `numbers` (lines that always get Joe), `callers` (people who always get Joe), `ownerPhone` (your phone gets Joe, default true), `maxMinutes` (default 30), `notes` |

## Putting calls through

The receptionist knows who handles what from `staff`, but never their numbers. When a caller
needs someone, it asks them to hold, and that person's phone rings with who is calling and why
("Jon Doe, Simon's landlord, is on the line about the boiler inspection. Press 1 to talk to them
now."). Pressing 1 connects them; if they don't answer or decline, the receptionist comes back
and takes a message. It only rings people in the directory, never a number a caller gives, and
after hours only people with `duringHoursOnly: false`. Regular Joe never puts calls through.

## Booking appointments

With `booking` set and the calendar connected, the receptionist offers two or three free times
inside business hours (busy times, the buffer, notice and how far ahead all count), reads the
time and name back, and books only after a clear yes. The event holds the caller's number, so a
caller can hear, move or cancel only appointments booked from the number they are calling from;
a withheld number can book but not change anything.

## Payments

The receptionist never takes card details by voice. It texts the caller one of the `payments`
links instead, to the number they are calling from. If a caller starts reading out a card
number it stops them, and summaries mask anything that looks like one.

## Call summaries

After each business call, the numbers and addresses in `summaries` get a summary. The text is
short enough for a lock screen ("Jon Doe (landlord) called at 2:05 PM. Wants to confirm the
boiler inspection Thursday. Put through to Simon Newsome. Callback +1..."); the email adds the
to-do list and the transcript. After-hours calls are tagged. Anything that looks like a card
number is masked before sending. Each delivery is logged on the call as `call.summary_sent`.

How a call picks its mode: a call to one of Joe's `numbers`, from one of Joe's `callers`, or from
your own phone gets Joe; any other call gets `defaultMode`.

## Code

- `meeting-runtime/answerwell.py`: the profile, choosing the mode, the briefs and both modes' prompts.
- `meeting-runtime/business_hours.py`: open or closed now, and when it opens next.
- `meeting-runtime/phone_owner.py`: rings the staff member and connects them (`transfer_call`).
- `meeting-runtime/call_hooks.py` `deliver_summary`: texts and emails the summary.
- `meeting-runtime/booking.py`: free slots and the Google Calendar client.
- `meeting-runtime/answerwell_desk.py`: the booking and payment-link tools during a call.
- `meeting-runtime/phone_gateway.py`: reads the profile when a call arrives.
- `meeting-runtime/test_answerwell.py`: tests, including Jon Doe, Simon's landlord, being put
  through to Simon.

Still to do: a Receptionist page in the control panel to edit the profile, deleting recordings
after 30 days, and a "Connect Google Calendar" button in place of setting the token by hand.
