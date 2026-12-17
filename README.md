# AI front desk for small businesses (Telegram)

An AI assistant that answers a small business's clients in Telegram, books consultations, and hands
conversations to the owner when a human is needed. The owner controls everything from a separate
Telegram admin bot.

The demo is set up for a fictional immigration-services agency in Poznań, Poland ("Demo Pobyt").
All business data in `data/` is made up.

**At a glance:** 4 languages (RU, UK, PL, EN) · appointment booking · owner hand-off · output filters
against data leaks · red-team attack scenarios · 799 unit tests · deployed with Docker on a Linux VPS.

## Screenshots

The owner's side: every client gets a topic in the owner's Telegram group with a pinned card.

| Client card (demo client) | Control panel |
|---|---|
| ![Client card with service, status and last replies, plus buttons to take over the dialog, pause the bot or book the client](docs/client-card.png) | ![Control panel with clients, paused chats, status, reply mode, bookings and report](docs/control-panel.png) |

The card shows the service, the stage of the case, whether the bot is replying and whether the
client's identity is confirmed. The buttons let the owner take over the dialog, switch the bot off for
this client or book an appointment. The interface is in Russian, the language of the business owner;
the client in this example writes in Polish.

## My role

I built this project alone: the product idea and the offer for small businesses, the architecture,
all the code and tests, the prompts and the answer-quality checks, deployment on a VPS, and live tests
in Telegram.

## What it does

- **Answers clients in their language** (Russian, Ukrainian, Polish, English) using the business's own
  profile, price list and FAQ, and nothing outside them.
- **Books appointments**: working hours, Polish public holidays, slot conflicts, reminders. Bookings go to
  the local database or Google Calendar.
- **Knows when to step back**: complaints, refusals and unknown questions are escalated to the owner as a
  card with the client's words and a suggested reply. When the owner writes to a client, the bot stays
  silent.
- **Three reply modes**: fully automatic, drafts only (the owner approves each reply), or semi-automatic
  (drafts during working hours, automatic at night and on weekends).
- **Admin bot**: one forum topic per client, a client panel, drafts with edit/send buttons, weekly
  report, data export, pause per client or for everyone.
- **Voice messages and photos**: voice is transcribed; photos are passed to the owner.
- **Email channel** (optional): Gmail via IMAP/SMTP, replies prepared as drafts.
- **Long conversations**: rolling summaries keep the context short and the cost predictable.

## Safety

The bot works with client data (names, phones, case status), so a large part of the code is about not
saying what it shouldn't:

- `app/core/input_guard.py`: flags prompt-injection attempts and fake system tags in client messages
  (the model gets a warning, the owner sees the attempt in the report).
- `app/core/leak_guard.py`, `output_guard.py`: check every finished reply before it is sent and cut out
  case numbers, internal notes, other people's contacts or fragments of the system prompt.
- Client identity verification before any CRM data (case status, balance) is used in a reply.
- `app/tools/redteam.py`: a set of attack scenarios (impersonating staff, "debug mode", fake identity
  confirmation) run against the real model.
- Spending limits: per-client rate limits and a global daily reply ceiling.
- Encrypted database backups sent to the owner's Telegram.
- `STOP.md`: how the business owner stops the assistant and exports their data without a developer.

## Stack

Python 3.13, asyncio · OpenAI Responses API · aiogram (admin bot, Telegram Business) · Telethon
(alternative mode on a personal account) · SQLAlchemy + SQLite · Google Calendar API · Docker Compose on
a Linux VPS.

## Project layout

```
main.py                     entry point: starts the client channel, admin bot and background loops
app/config.py               settings from .env
app/core/                   message pipeline, prompts, LLM engine, guards, summaries, reports
app/channels/telegram/      client router (Business / userbot), admin bot, per-client topics
app/channels/email/         Gmail channel
app/booking/                working hours, slots, Google Calendar
app/db/                     models and repository
app/tools/                  CLI tools: quality check, red team, backups, export, history import
data/                       demo business profile, services, CRM table, working hours
tests/                      unit tests (unittest)
```

## Running it

You need a Telegram bot token from @BotFather and an OpenAI API key.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # fill in OPENAI_API_KEY, TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_ID
.\.venv\Scripts\python main.py
```

On a server: `docker compose up -d --build` (details in `DEPLOY.md`, in Russian).

## Tests

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -t .
```

Unit tests mock the model. Answer quality is checked separately against the real model with
`python -m app.tools.quality_check` (paid: it calls the OpenAI API).

## Status

Working demo, tested live in Telegram. Code comments and internal docs are in Russian.

## License

All rights reserved. The code is published for viewing; contact me if you want to use it.
