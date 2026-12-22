# Prompting a Feedback Loop: Sprinto outbound emails

I'm building a feedback loop for **the first outreach emails the AI drafts for Sprinto's Growth Lead**. Build it from the table below.

| Box | Decision | My answer |
|---|---|---|
| **Act** | What does the AI produce, and for whom? | A first outreach email (subject + body) for each good-fit lead: a Series A–C SaaS company that needs SOC 2 / ISO 27001 / GDPR. It's written from verified facts on the company's website and addressed to the right person (compliance/security head → CTO → CEO). It's for **Sprinto's Growth Lead**, who reviews every email before it goes out. |
| **Signal** | What can the human do? Which outputs move on? | Three actions on the dashboard: **Send untouched** (approve as written), **Edit then Send** (approve her version), or **Reject** with a reason (Opening too generic / Pitch comes too early / Ask too long / Wrong tone / Wrong facts / Wrong person). **Approved and edited emails move on** to sending. Rejected ones don't: she can press **Redraft from my edits** to get a new version. |
| **Capture** | What do we save each time: what the AI made, what the human changed it to, and the context for when it applies? | **What the AI made:** the original subject and body. **What she changed it to:** her final subject and body, or the reject reason. **Context:** contact role (Compliance/security, CTO, CEO/founder, Role inbox), the company's verified signals (trust page, compliance gap, security hiring, enterprise sales…), funding round and the AI's opening line. Also the action, the % of text changed, the week and the time. |
| **Store** | Where do the records live? | The `feedback` table in the same SQLite database as the leads (`data/leads.db`). One record per draft version, so redrafting a rejected email keeps the rejection. Undo removes that record so the numbers stay honest. |
| **Retrieve** | How many similar past records do we find, matching on meaning as well as exact words? | The **3 most similar** past records (`retrieve_k: 3`). Similarity = **40% meaning** (Gemini embeddings of the context, cosine similarity) + **30% exact words** (word overlap) + **20% same contact role** + **10% shared signals**. Edits and rejections get a small boost over untouched approvals because they teach more. Records for the same company are skipped. |
| **Apply** | Where do they go in the AI's instructions? | In the drafting prompt, in this order: (1) what Sprinto does → (2) **FIXED RULES** → (3) the lead's verified facts → (4) **"Her past edits on similar leads"**, each shown as "AI wrote → she changed it to" or "she rejected it because…" → (5) the task. The examples come **after** the rules and are labelled "copy her style, not the other companies' facts", so rules always win. |
| **Measure** | One number per kind of case per week: the disagreement score. | **One number per contact role per week.** Sent untouched = 0, edited = % of words changed (her name in the signature doesn't count), rejected = 100. The score is the average, shown only once there are at least **5** reviewed emails (`min_outputs: 5`), and **flagged when it goes above 30** (`flag_above: 30`). Lower is better: it should fall week by week as the AI learns. |
| **Rules** | What must be right every time? These are fixed rules and never come from past records. | 1. Use only verified facts about the company; never invent facts, numbers or names. 2. The first line after the greeting is about the company, not Sprinto. 3. Pitch Sprinto only after the opening, in 1–2 sentences. 4. Never say Sprinto issues certificates or makes a company compliant: auditors do. 5. End with **one** short question asking for a 30-minute call. 6. At most 120 words; subject at most 8 words. 7. Sign off "[Your name] / Growth Lead, Sprinto". 8. Plain English, no buzzwords. **Plus, in code:** no real lead is ever emailed without her pressing Send. These rules live in `config/evidence_map.yaml` and are **checked in code after every AI draft**: if the AI breaks one, it gets one retry, then falls back to the safe template. |

## Where each box lives in the code

| Box | Where |
|---|---|
| Act | `scraper/feedback.py` → `ai_draft()`; plain template in `scraper/drafts.py` |
| Signal | Dashboard buttons: Send / Reject / Redraft (`scraper/web.html`); `update_draft()` in `scraper/web.py` |
| Capture + Store | `feedback.record()` → `feedback` table |
| Retrieve | `feedback.embed()`, `similarity()`, `retrieve()` |
| Apply | `feedback.build_prompt()` |
| Measure | `feedback.share_changed()`, `weekly_scores()` → "How the AI is learning from you" panel |
| Rules | `config/evidence_map.yaml` → `feedback.rules`; enforced by `feedback.check_rules()` |

## How it maps to the case

The Growth Lead's three complaints become reject reasons and get fed back into the next drafts: *opening too generic*, *pitch too early* and *ask too long*. Each one is also guarded by a fixed rule, so even before there's enough history the AI can't make those mistakes badly.
