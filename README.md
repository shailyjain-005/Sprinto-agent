# Sprinto outreach agent

An AI agent for Sprinto's Growth Lead. It finds companies that need SOC 2, ISO 27001 or GDPR, writes the first
email for her approval, answers the replies, books the call and learns from her edits.

Built for the case study *The Monday List* (Masters' Union, PGP AIAS).

> **Safe by default:** the agent can only email addresses on an allow list you control.
> Real leads it finds are never emailed.

## What it does

```text
Find companies → Check fit → Find the person → Draft email → She reviews → Read replies → Book the call
                                                    ↑             │
                                                    └─── Learn ───┘
                                                  from her edits and rejections
```

| Step | What happens |
|---|---|
| **1. Find leads** | Reads funding news (TechCrunch, Google News), or takes your own list of websites. Visits each website and decides: *Good fit*, *Check yourself* or *Not a fit*, with quotes as proof. Then finds the right person and their email. |
| **2. Write emails** | Drafts a first email for every good fit, using verified facts only. She sends, edits or rejects it. |
| **3. Reply and book** | Checks Gmail every 10 seconds. Answers, offers free times, books the call with a Google Meet link and logs it in Zoho CRM. Pricing, legal or unclear questions are handed to her. |
| **4. Learn** | Saves every edit and rejection. New drafts use her 3 most similar past edits, and a weekly score shows how much she still has to change. |

## Quick start

You need Python 3.10 or newer.

```bash
git clone https://github.com/shailyjain-005/Sprinto-agent.git
cd Sprinto-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m scraper.web
```

Open **http://localhost:8765**, click **Find new leads** and paste a few websites.

It starts without any keys, using simple keyword rules. Add the services below to unlock the rest.

## Connect the services

Keys go in `.env`. Restart the dashboard after changing it.

| Service | Used for | Setup |
|---|---|---|
| **Gemini** | Reading websites, writing emails, running the reply agent | `GEMINI_API_KEY` |
| **Hunter.io** | Finding a named person's email | `HUNTER_API_KEY` |
| **Gmail and Google Calendar** | Reading replies, sending, booking | Create a *Desktop app* OAuth client in Google Cloud Console with the Gmail and Calendar APIs enabled. Save it as `secrets/google_client.json`, then run `.venv/bin/python -m scraper.google connect` |
| **Zoho CRM** | Leads, notes, meetings | Create a *Self Client*, fill in the three `ZOHO_` values, then run `.venv/bin/python -m scraper.zoho connect` within 10 minutes |
| **Supabase** | Online copy of the database | `DATABASE_URL` (Session pooler link) |
| **Resend or SMTP** | Sending, if Google isn't connected | `RESEND_API_KEY`, or the `SMTP_` values |

Set who the agent may email with `TEST_RECIPIENT` and `ALLOWED_RECIPIENTS`. Then add your name in **Settings**:
replies are only sent automatically once there is a name to sign them with.

## Rules the AI can't break

These are enforced in code, not left to the prompt.

- **Who gets emailed:** only addresses on the allow list. An empty list blocks everyone.
- **First emails:** never sent without a click on **Send**.
- **Proof:** every quote must really appear on the company's page, or it is thrown away.
- **Fit decision:** Gemini collects the evidence. Plain rules make the decision.
- **Bookings:** 30 minutes, weekdays, 10am to 6pm IST, with a 15-minute gap on both sides so calls are never back to back.
- **Confirmations:** the time is booked first, then confirmed. If booking fails, no email goes out.

Replies to customers on the allow list are sent automatically by default. Turn **Auto-send** off in Settings to approve each one.

## How it's built

A Python backend, one HTML page for the dashboard, and SQLite. No web framework.

| Part | File |
|---|---|
| All rules and settings | [`config/evidence_map.yaml`](config/evidence_map.yaml) |
| Dashboard | `scraper/web.py`, `scraper/web.html` |
| News sources and website reading | `scraper/sources.py`, `scraper/fetch.py`, `scraper/loop.py` |
| Evidence and fit decision | `scraper/ai.py`, `scraper/qualify.py` |
| Finding the contact | `scraper/contacts.py` |
| Drafting and learning | `scraper/drafts.py`, `scraper/feedback.py` |
| Reply and booking agent | `scraper/agent.py`, `scraper/slots.py` |
| Gmail and Calendar, Zoho, sending | `scraper/google.py`, `scraper/zoho.py`, `scraper/mailer.py` |
| Database and Supabase copy | `scraper/db.py`, `scraper/cloud.py` |

**Why it's an agent, not a fixed pipeline:** for each reply, Gemini chooses the next step from six tools: find free
slots, draft a reply, book, hand over to a human, follow up later, or close the lead.

**Why SQLite and Supabase:** the dashboard reads a local file, so it stays fast. Changed tables are copied to Supabase
about every 15 seconds, and `python -m scraper.cloud restore` rebuilds the local file from that copy.

More detail: [how the feedback loop works](FEEDBACK_LOOP.md) · [component map](docs/agent_component_map.png)
(the original design; the final build uses Gmail instead of Resend and checks for replies every 10 seconds)

## Other commands

```bash
.venv/bin/python -m scraper.run                       # find leads from news, without the dashboard
.venv/bin/python -m scraper.run --input monday.txt    # check your own list of websites
.venv/bin/python -m scraper.cloud check               # compare the local database with Supabase
.venv/bin/python -m unittest discover -s tests        # run the 21 offline tests
```

To find leads every weekday at 8 AM, add this with `crontab -e`:

```
0 8 * * 1-5 /full/path/to/Sprinto-agent/scripts/run_daily.sh
```

## Limits

- **It runs on your computer.** Replies are handled only while the dashboard is running and the computer is awake.
- **G2, Indeed, Wellfound and Dealroom** are not scraped, because they block it. Hiring signals come from careers pages and public job boards.
- **Websites built only with JavaScript** show little text, so they are marked *Check yourself*.
- **Hunter.io's free plan** has a small monthly limit. Without it, only emails printed on the website are found.
- **Some emails are likely, not confirmed.** The dashboard shows how sure Hunter.io is.

## Privacy

`.env`, `secrets/`, `data/` and `output/` are ignored by Git, so keys, sign-ins, leads and conversations stay out of the repo.
