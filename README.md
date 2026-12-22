# Sprinto lead scraper: discovery → qualification → email

Builds the **Lead Discovery** part of the components map: it finds Series A–C B2B software companies,
checks each website against a written rubric, and finds the right person's email.
It stops at the email: drafting, replies and booking are not part of this scraper.

## How it maps to the component map

| Map box | Where in the code |
|---|---|
| **Trigger**: daily cron, 8 AM weekdays | `scripts/run_daily.sh` + crontab line below |
| **Input**: TechCrunch, Dealroom, Google News RSS | `scraper/sources.py` (TechCrunch + Google News RSS; Dealroom via `--input` export) |
| **Stage 1 rubric**: Series A–C, B2B software/SaaS | `stage1` in `config/evidence_map.yaml`; `shortlist_from_news()` |
| **Shortlist 10, remove duplicates** | `shortlist_size`, dedupe by name/domain + skip anything checked in the last 60 days (SQLite) |
| **Input**: G2, Indeed, Wellfound, Greenhouse, company website | Company website + **Greenhouse / Lever / Ashby public job APIs** (see limits) |
| **Stage 2 ICP rubric**: security, compliance, enterprise, hiring signals | `signals` in the Evidence Map |
| **Scraping loop**: scrape homepage → extract data → qualify → fetch another page | `scraper/loop.py` |
| **Limit: max 4 extra pages per company** | `loop.max_extra_pages` |
| **Qualify: is there enough evidence?** | `scraper/qualify.py`: plain rules, no AI |
| **Not a fit → Drop / limit reached → Flag for human** | `disqualifiers`, `loop.fallback_at_limit` |
| **AI (Gemini)** | `scraper/ai.py`: reads pages, returns evidence with exact quotes |
| **POC rubrics**: Compliance/Security → CTO → CEO | `poc_hierarchy` |
| **Find contacts via Hunter.io using role hierarchy** | `scraper/contacts.py` (+ fallback: emails printed on the site) |
| **Store all relevant data in the database** | `scraper/db.py` → `data/leads.db` |
| **Output: daily record** (ICP-fit companies, POC email, evidence, status) | `output/daily_record_YYYY-MM-DD.html` and `.csv` |

## Why the decisions can be defended

* **Every rule is in one file**, `config/evidence_map.yaml`: signals, weights, the fit threshold, the page limit,
  the fallback and the POC hierarchy. Change the file, not the code.
* **The AI finds evidence. It does not decide.** Gemini returns a verbatim quote and URL for each signal.
  The code checks that each quote really appears on that page and **throws away any quote it can't find**,
  so invented evidence never counts. The fit / drop / flag decision is made by plain rules in `qualify.py`.
* **The loop is targeted.** When evidence is missing, it fetches the kind of page most likely to have it
  (no compliance signal yet → trust/security page; no hiring signal → careers or the job board).
* Every page read, every quote and every loop iteration is stored in SQLite, so you can always answer
  "why is this company on the list?".

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # add GEMINI_API_KEY and HUNTER_API_KEY (both optional)
```

## Run

```bash
.venv/bin/python -m scraper.run                       # daily: news → shortlist 10 → qualify → emails
.venv/bin/python -m scraper.run --input monday.txt    # your Monday list of websites (or a Dealroom CSV)
.venv/bin/python -m scraper.run --no-ai --limit 3     # without Gemini, 3 companies
```

**Web screen (MVP):** `.venv/bin/python -m scraper.web`, then open http://localhost:8765. Paste websites or
pick "From funding news", press Run, and watch each company go through the loop and come out with an email.

`--input` takes a `.txt` with one website per line, or a CSV with a `domain`/`website`/`url` column
(optional `name` and `funding_round` columns).

Open `output/daily_record_<date>.html` for the result: each company's status, score, the quoted evidence
with links, and the point of contact (name, title, email, tier, Hunter confidence).

## Schedule (8 AM, weekdays)

`crontab -e` and add (the machine's clock should be on India time):

```
0 8 * * 1-5 /full/path/to/sprinto-scraper/scripts/run_daily.sh
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The tests are offline. They serve three fake websites locally and use a fake Hunter.io, and they cover:
the loop going from homepage to trust page to "fit", a JavaScript-only site hitting the limit and being flagged,
a public company being dropped, invented quotes being rejected, the POC hierarchy, and email extraction.

## Limits to know

* **G2, Indeed, Wellfound and Dealroom** block scrapers and their terms forbid it, so they are not scraped.
  Hiring signals come from the company's careers page and the public Greenhouse, Lever and Ashby job-board
  APIs. For Dealroom, export a list and use `--input`.
* **Without Gemini** the keyword rules work but are blunt: they can't read funding stage or company size
  reliably, so big companies can pass as "fit". Use Gemini for real runs.
* **JavaScript-only websites** return almost no text. They are flagged for a human, with a note.
* **Domains guessed from a company name** (e.g. "Axis" → axis.com) can be the wrong company. Those rows
  carry a note telling you to check.
* **Hunter.io's free plan** has a small monthly search quota. Without Hunter, the scraper uses emails printed
  on the site (security@, privacy@ …), which are role inboxes, not named people.
* The scraper respects `robots.txt`, waits 1 second between requests to the same site, and reads at most
  5 pages per company.
