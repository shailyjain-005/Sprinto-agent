Build a local "Lead Dashboard" for Sprinto's outbound team. Sprinto sells compliance automation
(SOC 2, ISO 27001, GDPR) to SaaS companies. The tool takes company websites (or this week's funding
news), decides whether each company is a good fit for Sprinto using quoted evidence from its own
website, finds the right person's email, and shows everything on one simple dashboard.
It stops at the email: no email drafting, sending, reply handling or calendar booking.

## Tech
- Python 3.11+, only these packages: requests, beautifulsoup4, PyYAML.
- Web server: Python standard library (http.server, ThreadingHTTPServer) on http://localhost:8765.
- Storage: SQLite (data/leads.db).
- Front end: one HTML file with plain CSS and vanilla JavaScript. No frameworks, no build step.
- Optional keys in a .env file: HUNTER_API_KEY (contacts), GEMINI_API_KEY and GEMINI_MODEL
  (default gemini-2.5-flash). Everything must still run with no keys.

## 1. Evidence Map (config/evidence_map.yaml)
All rules live in this one file, so every decision can be explained:
- stage1: shortlist_size 10, news_days 7, dedupe_window_days 60,
  funding_rounds_allowed [series_a, series_b, series_c], rss_feeds
  [https://techcrunch.com/category/fundraising/feed/], google_news_queries
  ['"Series A" SaaS raises', '"Series B" SaaS raises', '"Series C" B2B software raises'].
- loop: max_extra_pages 4, min_homepage_chars 400, fallback_at_limit flag,
  page_priority [trust, security, careers, jobs, pricing, about], link_patterns per page kind,
  path_guesses (/trust, /trust-center, /security, /careers, /jobs, /pricing, /about),
  trust_hosts (safebase.io, trust.vanta.com, app.vanta.com, trust.drata.com, trustcenter, conveyor.com, whistic.com).
- decision: fit_score 50, min_signals 2, funding_in_range_weight 15.
- signals (each has weight, plain description, look_on page kinds, keyword regexes):
  b2b_software (gate, 10), compliance_gap (30: SOC 2/ISO "in progress", "working towards"…),
  compliance_mentioned (10), trust_page (10), enterprise_motion (20: SSO, SAML, SCIM, enterprise plan,
  contact sales, audit logs), security_hiring (25), enterprise_sales_hiring (15).
- disqualifiers: consumer_only, not_software, too_large (NASDAQ/NYSE ticker, investor relations,
  Series D+), compliance_vendor (a Sprinto competitor).
- poc_hierarchy (title regexes, best first): 1 compliance/security owner (CISO, head of security,
  compliance, GRC…), 2 CTO / VP or head of engineering, 3 CEO / founder. Use word boundaries so
  "Director" does not match "CTO".

## 2. Pipeline
1. Sources: either a pasted list of websites, or funding news (TechCrunch RSS + Google News RSS
   search, last 7 days). From headlines, get company name + round (Gemini if a key is set, otherwise
   a headline regex like "X raises $20M Series B"). Keep Series A–C only, skip companies seen in the
   last 60 days, find each website (news domain guess → Hunter company lookup → name.com/.io/.ai/.co)
   and confirm the company name appears on the homepage. Add a "check this is the right company"
   note when the domain was only guessed from the name.
2. Scraping loop per company: fetch homepage → extract evidence → qualify → if more info is needed,
   fetch the next most useful page (pick the page kind that could show a still-missing signal,
   e.g. trust page for compliance, careers or job board for hiring) → repeat, at most 4 extra pages.
   Read open roles from the public Greenhouse, Lever and Ashby job-board APIs when the careers page
   links to them. Respect robots.txt, wait 1 second between requests to the same site, 15 s timeout.
   Treat a guessed page that redirects home or has the same text as the homepage as "not found".
   Do not scrape G2, Indeed, Wellfound or Dealroom.
3. Extraction: Gemini (JSON output, temperature 0.1) returns, for every signal and disqualifier,
   present true/false + an exact quote + the page URL. Then VERIFY every quote really appears on
   that page (normalise case/whitespace/quotes); throw away any quote that is not found.
   Without Gemini, use the keyword regexes from the Evidence Map to produce the same structure.
4. Qualify (plain code, not AI): any disqualifier or a funding stage outside Series A–C → drop.
   Gate present + score ≥ 50 + at least 2 signals → fit. Otherwise fetch more if allowed,
   else flag for a human ("Check yourself").
5. Contacts (fit companies only): Hunter.io domain-search (header X-API-KEY, departments
   executive,it,legal,management, then without a filter if empty). Pick the person by the POC
   hierarchy, then by Hunter confidence. Keep name, title, email, confidence, verification status.
   Also collect emails printed on the scraped pages (mailto links + text, skip junk like
   image@2x.png), rank security@/compliance@/privacy@ first, and use the top one if Hunter finds nobody.
6. Store everything in SQLite: runs, companies (unique domain, status, score, reason),
   pages, evidence (quotes + URLs), decisions (every loop iteration), contacts.

## 3. Server API
- GET /            → the dashboard HTML.
- POST /api/run    → body {sites: [...], news: bool, limit: 10, ai: true}; starts a background run;
                     409 if one is already running, 400 if no sites and not news.
- GET /api/state   → {running, stage, current (domain being checked), total, results: [...]}.
- GET /api/leads   → every company ever checked, newest first, with its latest status, reason,
                     checked date, email, contact name/title/source, confidence, verification,
                     other emails, evidence [{key, bad, quote, url}], pages read, news headline + link.

## 4. Dashboard design (keep it simple and clean — the user is not technical)
- Light page, max width 1100px, background #f7f7f8, white cards with 1px #e6e6e9 border and 12px
  radius, system font, accent colour #4b3fd1. Plain English everywhere; no scores, logs or jargon.
- Header: "Lead Dashboard", subtitle "Every company checked, whether it fits Sprinto, and who to
  email.", and a purple "+ Find new leads" button on the right.
- "+ Find new leads" opens a small panel: a textarea ("Paste company websites, one per line"),
  a "Check these websites" button, a link "or use this week's funding news", and Close.
  While running, show one line like "Checking posthog.com (2 of 4)" and a thin progress bar;
  new companies appear in the table as they finish. Poll /api/state every 800 ms.
- Four clickable number tiles that also filter the table: Companies checked (black),
  Good fits (green #1e7b3c), Emails ready (purple), Need your check (amber #a65d00).
  The active tile gets a purple outline.
- Toolbar: title of the current filter, a search box ("Search company or email"),
  and "Download CSV" (exports what is visible: Company, Website, Status, Email, Contact, Why, Checked).
- Table columns: Company (bold name + grey domain) | Status pill | Who to email | Why | Checked date.
  - Status pills: "Good fit" (green), "Check yourself" (amber), "Not a fit" (grey).
  - Who to email: the email in bold monospace with a small Copy button; under it the person's
    name in bold and their title, or "found on their website"; then a trust line:
    "✓ Confirmed email" in green if Hunter verification is valid, otherwise
    "Likely email (83% sure), not confirmed" in amber. No email: "Not found yet" for fits, "—" otherwise.
  - Why: one short sentence built from the verified signals, e.g. "It sells software to businesses,
    talks about SOC 2, ISO or GDPR, has a security page." Plain phrases: b2b_software "sells software
    to businesses", compliance_gap "is working towards SOC 2 / ISO 27001", compliance_mentioned
    "talks about SOC 2, ISO or GDPR", trust_page "has a security page", enterprise_motion "sells to
    large companies", security_hiring "is hiring for security", enterprise_sales_hiring "is hiring
    enterprise sales". Not a fit: "Too big: a public or late-stage company.", "Sells to consumers,
    not businesses.", "Not a software company.", "Sells compliance software itself (a competitor).",
    "Wrong funding stage (not Series A–C)." Check yourself: "Its website shows too little text to
    judge." or "Not enough proof on the website."
- Clicking a row expands it to show: pages read (homepage → trust → careers), other emails found on
  the site, the news headline it came from (linked), and each quote with a "page ↗" link.
- Under 760px wide: tiles in 2 columns, the table becomes stacked rows (company + status on top,
  email and reason below), no header row.
- Empty state: "No companies yet. Click + Find new leads to start."

## 5. Also include
- A CLI: `python -m scraper.run` (news) and `python -m scraper.run --input list.txt` (txt or CSV with
  a domain/website/url column), writing output/daily_record_<date>.html and .csv.
- scripts/run_daily.sh for cron at 8 AM on weekdays (India time).
- Offline unit tests with local fixture websites and a fake Hunter: a fit site that loops from
  homepage to its trust page, a JavaScript-only site that gets flagged, a public company that gets
  dropped, an invented quote that gets rejected, the POC hierarchy, and email extraction.

## Done means
Pasting tailscale.com, posthog.com and cal.com and pressing "Check these websites" shows each company
with a status, a one-line reason and, where found, an email with a Copy button. With a Hunter key, a
named person (e.g. a Security lead) appears with a Confirmed or Likely label.
