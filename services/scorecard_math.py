"""The rep scorecard's arithmetic, kept apart from the database so it can be tested alone.

Raw sub-scores are percentages (uncapped, None = no data). A card is built in this order:
1. target, focus and reach are multiplied by the rep's territory difficulty;
2. every sub-score is capped to 0-100;
3. the collection gate caps target and focus when collection is below the threshold;
4. missing sub-scores give their weight to the rest of their pillar, missing pillars to the others;
5. too little weight left -> "insufficient" (never red).
Spec: docs/superpowers/specs/2026-12-02-rep-scorecard-design.md."""
from __future__ import annotations

from datetime import date
from typing import Optional

DEFAULTS: dict = {
    # pillars and their sub-scores (each group sums to 100)
    "w_commercial": 50.0, "w_field": 25.0, "w_dv": 15.0, "w_integrity": 10.0,
    "sw_target": 60.0, "sw_focus": 20.0, "sw_collection": 20.0,
    "sw_reach": 40.0, "sw_frequency": 30.0, "sw_adherence": 30.0,
    "sw_gps": 50.0, "sw_shelf": 25.0, "sw_returns": 25.0,
    # status
    "green_min": 80.0, "yellow_min": 65.0, "min_weight": 60.0,
    # collection gate: collection below the threshold caps the sales sub-scores
    "gate_threshold": 75.0, "gate_cap": 70.0,
    # territory difficulty
    "mult_mature": 1.0, "mult_developing": 1.2, "mult_emerging": 1.5,
    # measures
    "gps_radius_m": 100.0, "shelf_target_pct": 30.0, "reach_tiers": "A,B",
    "close_after_days": 3.0,
    # PIP (phase 3)
    "pip_low_months": 2.0, "pip_low_total": 65.0, "pip_target_months": 3.0, "pip_target_pct": 60.0, "pip_days": 60.0,
    # manager advisor (phase 2): skill vs will
    "adv_credit_target": 90.0, "adv_credit_collection": 75.0, "adv_credit_share": 30.0,
    "adv_skill_adherence": 80.0, "adv_skill_visits": 80.0, "adv_skill_target": 70.0, "adv_skill_dv": 60.0, "adv_skill_noresult": 60.0,
    "adv_will_history": 75.0, "adv_will_drop": 20.0,
    "adv_territory_a": 60.0,
    # medical reps (instruction 8): their own pillars, from the doctor-visit KPIs (services/doctor_kpis.py)
    "mw_field": 40.0, "mw_quality": 25.0, "mw_dv": 15.0, "mw_integrity": 20.0,
    "msw_coverage": 40.0, "msw_frequency": 30.0, "msw_adherence": 30.0,
    "msw_quality": 60.0, "msw_objectives": 40.0,
    "msw_location": 60.0, "msw_ontime": 40.0,
    # visit integrity: more than burst_count visits within burst_window_s seconds = «متلاحقة»
    "burst_count": 3.0, "burst_window_s": 300.0,
    # the rep performance report's 4 proposed items (shown as «مقترح», never in the official total)
    "pw_collect_quality": 25.0, "pw_area": 25.0, "pw_market": 25.0, "pw_followup": 25.0, "market_hours": 6.0,
}
PROPOSED_KEYS = ("pw_collect_quality", "pw_area", "pw_market", "pw_followup")
ADVISOR_KEYS = tuple(k for k in DEFAULTS if k.startswith("adv_"))
CASES = ("credit", "skill", "will", "territory")
TEXT_KEYS = frozenset({"reach_tiers"})

PILLARS: dict[str, tuple[str, dict[str, Optional[str]]]] = {
    "commercial": ("w_commercial", {"target": "sw_target", "focus": "sw_focus", "collection": "sw_collection"}),
    "field": ("w_field", {"reach": "sw_reach", "frequency": "sw_frequency", "adherence": "sw_adherence"}),
    "dv": ("w_dv", {"dv": None}),
    "integrity": ("w_integrity", {"gps": "sw_gps", "shelf": "sw_shelf", "returns": "sw_returns"}),
}
PILLAR_LABELS = {"commercial": "المبيعات والتحصيل", "field": "الميدان والتغطية", "dv": "الدبل فيزيت", "integrity": "النزاهة والتدقيق"}

# a medical rep's card: no sales, so no territory multiplier and no collection gate
MEDICAL_PILLARS: dict[str, tuple[str, dict[str, Optional[str]]]] = {
    "field": ("mw_field", {"coverage": "msw_coverage", "frequency": "msw_frequency", "adherence": "msw_adherence"}),
    "quality": ("mw_quality", {"quality": "msw_quality", "objectives": "msw_objectives"}),
    "dv": ("mw_dv", {"dv": None}),
    "integrity": ("mw_integrity", {"location": "msw_location", "ontime": "msw_ontime"}),
}
MEDICAL_LABELS = {"field": "الميدان والتغطية", "quality": "جودة الزيارة", "dv": "الدبل فيزيت", "integrity": "النزاهة والتدقيق"}

OVERRIDABLE = frozenset(
    {w for w, _ in PILLARS.values()}
    | {sw for _, subs in PILLARS.values() for sw in subs.values() if sw}
    | {w for w, _ in MEDICAL_PILLARS.values()}
    | {sw for _, subs in MEDICAL_PILLARS.values() for sw in subs.values() if sw}
    | {"gps_radius_m", "shelf_target_pct", "reach_tiers", "gate_threshold", "gate_cap"}
)
MULTIPLIED = ("target", "focus", "reach")
GATED = ("target", "focus")
LEVELS = ("mature", "developing", "emerging")


def coerce(key: str, value):
    """A stored setting (text in the database) as the value the arithmetic uses."""
    if key in TEXT_KEYS:
        return ",".join(t.strip().upper() for t in str(value).split(",") if t.strip())
    return float(value)


def effective(company: dict, overrides: dict) -> dict:
    """The company settings with the rep's overrides on the keys a rep may override."""
    out = dict(company)
    for k, v in (overrides or {}).items():
        if k in OVERRIDABLE and v is not None:
            out[k] = coerce(k, v)
    return out


def validate(s: dict) -> list[str]:
    errors = []
    if abs(sum(float(s[w]) for w, _ in PILLARS.values()) - 100) > 0.01:
        errors.append("مجموع أوزان المحاور لازم يكون 100")
    for name, (_, subs) in PILLARS.items():
        keys = [sw for sw in subs.values() if sw]
        if keys and abs(sum(float(s[k]) for k in keys) - 100) > 0.01:
            errors.append(f"مجموع الأوزان الداخلية لمحور {PILLAR_LABELS[name]} لازم يكون 100")
    if abs(sum(float(s[w]) for w, _ in MEDICAL_PILLARS.values()) - 100) > 0.01:
        errors.append("مجموع أوزان محاور المندوب العلمي لازم يكون 100")
    for name, (_, subs) in MEDICAL_PILLARS.items():
        keys = [sw for sw in subs.values() if sw]
        if keys and abs(sum(float(s[k]) for k in keys) - 100) > 0.01:
            errors.append(f"مجموع الأوزان الداخلية لمحور {MEDICAL_LABELS[name]} (المندوب العلمي) لازم يكون 100")
    for k in ("green_min", "yellow_min", "min_weight", "gate_threshold", "gate_cap", "shelf_target_pct", *ADVISOR_KEYS):
        if not 0 <= float(s[k]) <= 100:
            errors.append(f"القيمة {k} لازم تكون بين 0 و 100")
    if abs(sum(float(s[k]) for k in PROPOSED_KEYS) - 100) > 0.01:
        errors.append("مجموع أوزان البنود المقترحة لازم يكون 100")
    if float(s["burst_count"]) < 1:
        errors.append("عدد الزيارات المتلاحقة لازم يكون 1 أو أكثر")
    if float(s["burst_window_s"]) <= 0:
        errors.append("مدة الزيارات المتلاحقة لازم تكون أكبر من صفر")
    if float(s["market_hours"]) <= 0:
        errors.append("ساعات السوق لازم تكون أكبر من صفر")
    if float(s["yellow_min"]) >= float(s["green_min"]):
        errors.append("حد الأصفر لازم يكون أقل من حد الأخضر")
    if float(s["gps_radius_m"]) <= 0:
        errors.append("مسافة GPS لازم تكون أكبر من صفر")
    tiers = [t for t in str(s["reach_tiers"]).split(",") if t]
    if not tiers or any(t not in ("A", "B", "C") for t in tiers):
        errors.append("فئات التغطية لازم تكون من A و B و C")
    for k in ("mult_mature", "mult_developing", "mult_emerging"):
        if float(s[k]) <= 0:
            errors.append("معامل الصعوبة لازم يكون أكبر من صفر")
            break
    return errors


def _r(v: float) -> float:
    return round(v + 0.0, 1)


def gps_score(matched: int, total: int) -> Optional[float]:
    return _r(matched / total * 100) if total else None


def shelf_score(with_count: int, visits: int, target_pct: float) -> Optional[float]:
    if not visits:
        return None
    if target_pct <= 0:
        return 100.0
    return _r(min(100.0, with_count / visits * 100 / target_pct * 100))


def returns_score(rate: Optional[float], company_rate: Optional[float]) -> Optional[float]:
    if rate is None or company_rate is None:
        return None
    if company_rate <= 0:
        return 100.0 if rate <= 0 else 0.0
    if rate <= company_rate:
        return 100.0
    if rate >= 2 * company_rate:
        return 0.0
    return _r((2 * company_rate - rate) / company_rate * 100)


def multiplier(levels: dict[int, str], accounts: dict[int, int], s: dict) -> float:
    """The rep's territory difficulty: his areas' multipliers weighted by their targeted accounts."""
    total = sum(n for n in accounts.values() if n > 0)
    if not total:
        return 1.0
    weighted = sum(float(s[f"mult_{levels.get(a, 'mature')}"]) * n for a, n in accounts.items() if n > 0)
    return round(weighted / total, 3)


def status_of(total: Optional[float], weight_present: float, s: dict) -> str:
    if total is None or weight_present < float(s["min_weight"]):
        return "insufficient"
    if total >= float(s["green_min"]):
        return "green"
    if total >= float(s["yellow_min"]):
        return "yellow"
    return "red"


def score_card(raw: dict[str, Optional[float]], mult: float, s: dict, medical: bool = False) -> dict:
    """``medical``: a medical rep's pillars (MEDICAL_PILLARS); no multiplier and no gate apply there."""
    spec, labels = (MEDICAL_PILLARS, MEDICAL_LABELS) if medical else (PILLARS, PILLAR_LABELS)
    if medical:
        mult = 1.0
    scores: dict[str, Optional[float]] = {}
    for _, subs in spec.values():
        for key in subs:
            v = raw.get(key)
            if v is None:
                scores[key] = None
                continue
            v = float(v) * (mult if key in MULTIPLIED and not medical else 1.0)
            scores[key] = max(0.0, min(100.0, v))
    collection = raw.get("collection")
    gate = not medical and collection is not None and float(collection) < float(s["gate_threshold"])
    if gate:
        for key in GATED:
            if scores[key] is not None:
                scores[key] = min(scores[key], float(s["gate_cap"]))

    pillars: dict[str, dict] = {}
    weight_present = 0.0
    weighted = 0.0
    for name, (wkey, subs) in spec.items():
        present = [(scores[k], float(s[sw]) if sw else 100.0) for k, sw in subs.items() if scores[k] is not None]
        sub_w = sum(w for _, w in present)
        if not present or sub_w <= 0:
            pillars[name] = {"score": None, "weight": float(s[wkey]), "label": labels[name]}
            continue
        p = sum(v * w for v, w in present) / sub_w
        pillars[name] = {"score": _r(p), "weight": float(s[wkey]), "label": labels[name]}
        weight_present += float(s[wkey])
        weighted += p * float(s[wkey])
    total = _r(weighted / weight_present) if weight_present > 0 else None
    return {
        "subs": {k: {"raw": None if raw.get(k) is None else _r(float(raw[k])), "score": None if v is None else _r(v)} for k, v in scores.items()},
        "pillars": pillars,
        "total": total,
        "status": status_of(total, weight_present, s),
        "gate_applied": gate,
        "weight_present": weight_present,
    }


def _ge(a: Optional[float], b: float) -> bool:
    return a is not None and a >= b


def _lt(a: Optional[float], b: float) -> bool:
    return a is not None and a < b


def advise(m: dict, s: dict) -> list[str]:
    """The manager advisor's cases for one rep, most urgent first (spec, phase 2). Missing numbers
    never fire a case."""
    f = lambda k: float(s[k])  # noqa: E731
    out = []
    if _ge(m.get("target"), f("adv_credit_target")) and (
            _lt(m.get("collection"), f("adv_credit_collection")) or _ge(m.get("bnp_share"), f("adv_credit_share"))):
        out.append("credit")
    if (_ge(m.get("adherence"), f("adv_skill_adherence")) and _ge(m.get("visits_pct"), f("adv_skill_visits"))
            and _lt(m.get("target"), f("adv_skill_target"))
            and (_lt(m.get("dv_close"), f("adv_skill_dv")) or _ge(m.get("no_result"), f("adv_skill_noresult")))):
        out.append("skill")
    hist_adh, adh = m.get("hist_adherence"), m.get("adherence")
    if _ge(m.get("hist_mean"), f("adv_will_history")) and hist_adh is not None and adh is not None \
            and adh <= hist_adh - f("adv_will_drop"):
        out.append("will")
    a, c = m.get("a_reach"), m.get("c_reach")
    if _lt(a, f("adv_territory_a")) and c is not None and c > a:
        out.append("territory")
    return out


def closeable(year: int, month: int, today: date, s: dict) -> bool:
    """A month closes on day ``close_after_days`` of the next month (Baghdad)."""
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    return today >= date(ny, nm, max(1, int(float(s["close_after_days"]))))


# ---------------------------------------------------------------- phase 3: PIP trigger and result rules
NEVER_COUNT = frozenset({"insufficient", "excluded"})


def months_consecutive(months: list[str]) -> bool:
    """Newest first; each month must be the calendar month before the one before it."""
    idx = [int(m[:4]) * 12 + int(m[5:7]) - 1 for m in months]
    return all(a - b == 1 for a, b in zip(idx, idx[1:]))


def _pip_run(window: list[dict], key: str, goal: float) -> bool:
    return all(
        r["status"] not in NEVER_COUNT and r[key] is not None and float(r[key]) < goal
        for r in window
    )


def pip_trigger(history: list[dict], s: dict) -> Optional[dict]:
    """The PIP rule that fires for one rep, or None. ``history`` is the closed months, newest first.
    low_total is checked first: N consecutive months with total below pip_low_total, or N consecutive
    months with target below pip_target_pct (N = pip_low_months / pip_target_months)."""
    for rule, key, goal_key, n_key in (
            ("low_total", "total", "pip_low_total", "pip_low_months"),
            ("low_target", "target", "pip_target_pct", "pip_target_months")):
        n = int(s[n_key])
        window = history[:n]
        if n <= 0 or len(window) < n:
            continue
        months = [r["month"] for r in window]
        if _pip_run(window, key, float(s[goal_key])) and months_consecutive(months):
            return {"rule": rule, "months": months, "values": [r[key] for r in window]}
    return None


def pip_result(numbers: dict, goals: dict) -> Optional[str]:
    """The system's suggestion at the end of a PIP: 'passed' when the total and the target both reach
    their goals, 'failed' when they are present and do not; None (no suggestion, «بيانات غير كافية»)
    when either is missing or the live month is insufficient/excluded. Thin data never suggests failure."""
    total, target = numbers.get("total"), numbers.get("target")
    if numbers.get("kind") == "medical":  # no sales target: the total alone decides
        if total is None or numbers.get("status") in NEVER_COUNT:
            return None
        return "passed" if float(total) >= float(goals["min_total"]) else "failed"
    if total is None or target is None or numbers.get("status") in NEVER_COUNT:
        return None
    return "passed" if float(total) >= float(goals["min_total"]) and float(target) >= float(goals["min_target"]) else "failed"
