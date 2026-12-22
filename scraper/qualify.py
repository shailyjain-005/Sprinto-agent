"""'Qualify: is there enough evidence?' — plain rules over verified evidence, set in the Evidence Map.

Outcomes (matching the component map):
  drop             not a fit (a disqualifier such as "already certified", a funding stage outside Series A-C, or the wrong size)
  fit              enough evidence -> go find contacts
  needs_more_info  fetch another page (careers, trust, pricing ...)
  flag             page limit hit and still undecided -> a human looks
"""
from __future__ import annotations

from .models import Decision


def _label(name: str) -> str:
    return name.replace("_", " ")


def qualify(ev: dict, emap: dict, known_round: str | None, can_fetch_more: bool) -> Decision:
    rules = emap["decision"]
    signals = emap["signals"]

    for name, d in ev["disqualifiers"].items():
        if d["present"]:
            return Decision("drop", 0, f'Not a fit: {_label(name)} - "{d["quote"][:160]}"')

    stage = known_round if known_round not in (None, "", "unknown") else ev.get("funding_stage")
    allowed = emap["stage1"]["funding_rounds_allowed"]
    if stage and stage != "unknown" and stage not in allowed:
        return Decision("drop", 0, f"Not a fit: funding stage is {_label(stage)}, outside {', '.join(map(_label, allowed))}")

    people, size = ev.get("employees"), rules.get("size")
    size_note = "size not stated"
    if people and size:
        band = f"{size['min']}-{size['max']}"
        if people > size["near_max"] or people < size["near_min"]:
            return Decision("drop", 0, f"Not a fit: size is {people} people, far outside {band}")
        size_note = f"{people} people" + ("" if size["min"] <= people <= size["max"] else f", just outside {band} but close enough")

    present = [n for n in signals if ev["signals"].get(n, {}).get("present")]
    missing = [n for n in signals if n not in present]
    score = sum(signals[n].get("weight", 0) for n in present)
    if stage in allowed:
        score += rules.get("funding_in_range_weight", 0)
    gates_missing = [n for n, s in signals.items() if s.get("gate") and n not in present]
    found = ", ".join(map(_label, present)) or "nothing yet"

    funding_ok = stage in allowed or not rules.get("funding_must_be_known")

    if not gates_missing and funding_ok and score >= rules["fit_score"] and len(present) >= rules["min_signals"]:
        return Decision("fit", score, f"Fit (score {score}/{rules['fit_score']}): {found}; {_label(stage or 'unknown')}; {size_note}; "
                        "no SOC 2 or ISO 27001 certificate found", present, missing)
    if can_fetch_more:
        return Decision("needs_more_info", score, f"Needs more info (score {score}/{rules['fit_score']}): {found}",
                        present, missing)
    gate_note = f"; never confirmed {', '.join(map(_label, gates_missing))}" if gates_missing else ""
    if not funding_ok:
        gate_note += "; funding stage not confirmed as Series A-C"
    status = "drop" if emap["loop"].get("fallback_at_limit") == "drop" else "flag"
    return Decision(status, score, f"Page limit reached, score {score}/{rules['fit_score']} ({found}){gate_note}",
                    present, missing)
