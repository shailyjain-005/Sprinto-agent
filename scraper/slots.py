"""Slot finder: the booking rules, in code. Never decided by the AI.

30-minute calls, weekdays, 10am-6pm IST, a free gap before and after every call
(never back to back), some notice, and at most N options per reply.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def allowed(start: datetime, rules: dict, busy: list[tuple[datetime, datetime]], now: datetime) -> str | None:
    """None if this start time follows every rule and is free; otherwise the reason it is not."""
    tz = ZoneInfo(rules["timezone"])
    s = start.astimezone(tz)
    e = s + timedelta(minutes=rules["meeting_minutes"])
    if DAYS[s.weekday()] not in rules["days"]:
        return "not a weekday"
    if s.time() < _t(rules["day_start"]) or e.time() > _t(rules["day_end"]) or e.date() != s.date():
        return f"outside {rules['day_start']}-{rules['day_end']} IST"
    if s < now + timedelta(hours=rules["min_notice_hours"]):
        return "too soon"
    if s > now + timedelta(days=rules["look_ahead_days"] + 1):
        return "too far ahead"
    buf = timedelta(minutes=rules["buffer_minutes"])
    for b0, b1 in busy:
        if s - buf < b1 and e + buf > b0:
            return "calendar is busy then (or right before/after)"
    return None


def find_slots(rules: dict, busy: list[tuple[datetime, datetime]], now: datetime,
               windows: list[tuple[datetime, datetime]] | None = None, limit: int | None = None) -> list[datetime]:
    """Free, rule-following starts on a 30-minute grid. `windows` = times the customer asked for
    (any time zone); without windows, the next free options: different days, and a mix of
    morning and afternoon (rules["offer_times"]), so the customer has a real choice."""
    tz = ZoneInfo(rules["timezone"])
    limit = limit or rules["max_offer"]
    step = timedelta(minutes=30)
    cands: list[datetime] = []
    d0 = now.astimezone(tz).date()
    for i in range(rules["look_ahead_days"] + 1):
        day: date = d0 + timedelta(days=i)
        t = datetime.combine(day, _t(rules["day_start"]), tz)
        end = datetime.combine(day, _t(rules["day_end"]), tz)
        while t + timedelta(minutes=rules["meeting_minutes"]) <= end:
            if windows is None or any(w0 <= t and t + timedelta(minutes=rules["meeting_minutes"]) <= w1 for w0, w1 in windows):
                if allowed(t, rules, busy, now) is None:
                    cands.append(t)
            t += step
    # pick: one per day first, then fill
    by_day: dict[date, list[datetime]] = {}
    for c in cands:
        by_day.setdefault(c.date(), []).append(c)
    aims = rules.get("offer_times") if windows is None else None      # the customer asked for a time: just the earliest that fits
    picked: list[datetime] = []
    for i, (day, free) in enumerate(by_day.items()):
        if len(picked) == limit:
            return sorted(picked)
        if aims:
            aim = datetime.combine(day, _t(aims[i % len(aims)]), tz)
            picked.append(min(free, key=lambda t: (abs(t - aim), t)))
        else:
            picked.append(free[0])
    for c in cands:
        if len(picked) >= limit:
            break
        if c not in picked:
            picked.append(c)
    return sorted(picked)


def label(dt: datetime, other_tz: str | None = None) -> str:
    """'Tue 23 Dec, 3:00 pm IST (9:30 am GMT)'."""
    ist = dt.astimezone(ZoneInfo("Asia/Kolkata"))
    out = ist.strftime("%a %d %b, %-I:%M %p IST").replace("AM", "am").replace("PM", "pm")
    if other_tz and other_tz not in ("Asia/Kolkata", "Asia/Calcutta", "IST"):
        try:
            o = dt.astimezone(ZoneInfo(other_tz))
            out += o.strftime(" (%-I:%M %p ") .replace("AM", "am").replace("PM", "pm") + (o.tzname() or other_tz) + ")"
        except Exception:
            pass
    return out
