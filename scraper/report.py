"""Daily record: ICP-fit companies with POC email, evidence and status (CSV + an HTML page to open)."""
from __future__ import annotations

import csv
from html import escape
from pathlib import Path

from .models import Result

ORDER = {"fit": 0, "flag": 1, "drop": 2, "needs_more_info": 3}
COLORS = {"fit": "#1f7a4d", "flag": "#a86400", "drop": "#8a8a8a"}


def _evidence_lines(res: Result) -> list[tuple[str, str, str]]:
    ev = res.evidence or {}
    out = [(n.replace("_", " "), i["quote"], i["url"]) for n, i in ev.get("signals", {}).items() if i["present"]]
    out += [("NOT A FIT: " + n.replace("_", " "), i["quote"], i["url"])
            for n, i in ev.get("disqualifiers", {}).items() if i["present"]]
    if ev.get("funding_quote"):
        out.append((f"funding: {ev['funding_stage'].replace('_', ' ')}", ev["funding_quote"], ""))
    return out


def write_daily_record(results: list[Result], out_dir: Path, date: str) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results = sorted(results, key=lambda r: (ORDER.get(r.decision.status, 9), -r.decision.score))

    csv_path = out_dir / f"daily_record_{date}.csv"
    with csv_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "company", "domain", "status", "score", "reason", "funding_round", "poc_name",
                    "poc_title", "poc_email", "poc_confidence", "poc_tier", "poc_source", "other_emails",
                    "evidence", "pages_checked", "source_url", "notes"])
        for r in results:
            c, p = r.company, r.contact or {}
            w.writerow([date, c.name, c.domain, r.decision.status, r.decision.score, r.decision.reason,
                        c.funding_round or (r.evidence or {}).get("funding_stage", ""), p.get("name", ""),
                        p.get("title", ""), p.get("email", ""), p.get("confidence", ""), p.get("tier", ""),
                        p.get("source", ""), "; ".join(r.other_emails),
                        " | ".join(f'{s}: "{q}" ({u})' for s, q, u in _evidence_lines(r)),
                        len(r.pages), c.source_url, " ".join(r.notes)])

    rows = []
    for r in results:
        c, p, st = r.company, r.contact or {}, r.decision.status
        ev_html = "".join(
            f'<li><b>{escape(s)}</b>: “{escape(q)}”' + (f' <a href="{escape(u)}">source</a>' if u else "") + "</li>"
            for s, q, u in _evidence_lines(r)) or "<li class=muted>no quoted evidence</li>"
        if p.get("email"):
            poc = (f"<b>{escape(p.get('name') or '-')}</b><br>{escape(p.get('title') or '')}<br>"
                   f"<a href='mailto:{escape(p['email'])}'>{escape(p['email'])}</a>"
                   f"<div class=muted>{escape(p.get('tier') or '')} · {escape(p.get('source') or '')}"
                   + (f" · {p['confidence']}% confidence" if p.get("confidence") else "") + "</div>")
        else:
            poc = "<span class=muted>—</span>"
        if r.other_emails:
            poc += f"<div class=muted>also on site: {escape(', '.join(r.other_emails[:4]))}</div>"
        notes = f"<div class=muted>{escape(' '.join(r.notes))}</div>" if r.notes else ""
        src = f'<div class=muted><a href="{escape(c.source_url)}">{escape(c.headline or "source")}</a></div>' if c.source_url else ""
        rows.append(f"""<tr><td><b>{escape(c.name or c.domain)}</b><br><a href="https://{escape(c.domain)}">{escape(c.domain)}</a>{src}</td>
<td><span class=badge style="background:{COLORS.get(st, '#555')}">{escape(st)}</span><div class=score>{r.decision.score}</div></td>
<td>{escape(r.decision.reason)}<ul>{ev_html}</ul>{notes}<div class=muted>{len(r.pages)} page(s) read</div></td>
<td>{poc}</td></tr>""")

    counts = {s: sum(r.decision.status == s for r in results) for s in ("fit", "flag", "drop")}
    html_path = out_dir / f"daily_record_{date}.html"
    html_path.write_text(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Daily record {date}</title>
<style>
body{{font:14px/1.45 -apple-system,Segoe UI,sans-serif;margin:32px;color:#1a1a1a}}
h1{{margin:0 0 4px}} .muted{{color:#777;font-size:12px}} table{{border-collapse:collapse;width:100%;margin-top:20px}}
td,th{{border-bottom:1px solid #e5e5e5;padding:12px 10px;vertical-align:top;text-align:left}} th{{font-size:12px;color:#555}}
.badge{{color:#fff;border-radius:4px;padding:2px 8px;font-size:12px}} .score{{font-size:20px;font-weight:600;margin-top:6px}}
ul{{margin:6px 0;padding-left:18px}} a{{color:#1d4ed8}}
</style></head><body>
<h1>Daily record — {date}</h1>
<div class=muted>{counts['fit']} fit · {counts['flag']} flagged for a human · {counts['drop']} dropped</div>
<table><tr><th>Company</th><th>Status</th><th>Why (quoted evidence)</th><th>Point of contact</th></tr>
{''.join(rows)}</table></body></html>""")
    return html_path, csv_path
