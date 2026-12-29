"""«نصيحة للمدير» under each card of the rep performance report: fixed rules on the numbers (no AI).
Edit the rules here. A rule = the section it belongs to, a condition on the section's data (and, when it
needs them, the other sections'), and the text; {placeholders} are filled from what ``fill`` returns.
Tips are never sent to a rep: routers/rep_performance.py only asks for them for managers and the admin."""
from __future__ import annotations

from typing import Callable, Dict, List


def _names(items, n: int = 5) -> str:
    items = [str(x) for x in items if x]
    return "، ".join(items[:n]) + ("…" if len(items) > n else "")


def _days(items, n: int = 6) -> str:
    return "، ".join(d[8:10] + "/" + d[5:7] for d in items[:n]) + ("…" if len(items) > n else "")


Rule = Dict[str, object]

RULES: List[Rule] = [
    # السايكل بلان
    {"section": "plan", "when": lambda d, a: d.get("planned", 0) > 0 and (d.get("kept", 0) / d["planned"] * 100) < 50,
     "fill": lambda d, a: {"days": _days(d.get("low_days") or []) or "—"},
     "text": "راجع وياه الأيام اللي اشتغل بيها برا الخطة: {days}"},
    {"section": "plan", "when": lambda d, a: d.get("planned", 0) == 0 and d.get("visits", 0) > 0,
     "text": "يزور بدون خطة يومية: خليه يسوي Auto-Fill كل صبح"},
    # الدوام
    {"section": "attendance", "when": lambda d, a: d.get("absent_days", 0) > 0,
     "fill": lambda d, a: {"n": d["absent_days"], "days": _days(d.get("absent_dates") or [])},
     "text": "{n} يوم دوام بدون زيارة ولا إجازة ({days}): اسأله عنهم، وإذا كانت إجازة خليه يقدمها من صفحة الإجازات"},
    # مدة العمل
    {"section": "time", "when": lambda d, a: d.get("early_start_days", 0) > 0,
     "fill": lambda d, a: {"n": d["early_start_days"]},
     "text": "ضغط «بدأ اليوم» قبل أول زيارة بساعتين أو أكثر ({n} يوم): اتفق وياه على وقت بداية ثابت"},
    {"section": "time", "when": lambda d, a: d.get("mean_hours") is not None and d["mean_hours"] < d.get("market_hours", 6) * 0.6,
     "fill": lambda d, a: {"h": d["mean_hours"], "m": d.get("market_hours", 6)},
     "text": "معدل وقته بالسوق {h} ساعة من {m}: راجع وياه ترتيب الزيارات حتى يطول يومه بالسوق"},
    # النزاهة
    {"section": "integrity", "when": lambda d, a: d.get("collection_visits", 0) > 0 and d.get("collection_no_money", 0) / d["collection_visits"] > 0.5,
     "fill": lambda d, a: {"names": _names([x["name"] for x in ((a.get("owed") or {}).get("top") or [])]) or "—"},
     "text": "خلي كل زيارة استحصال تنسجل بنتيجة، وسوّي دبل فيزيت على أكبر 5 ديون: {names}"},
    {"section": "integrity", "when": lambda d, a: d.get("burst", 0) > 0 or d.get("gap_3min", 0) >= 5,
     "fill": lambda d, a: {"b": d.get("burst", 0), "g": d.get("gap_3min", 0)},
     "text": "زيارات متلاحقة ({b}) وزيارات بفرق 3 دقايق أو أقل ({g}): افتح أيامها من الجدول وتأكد منها وياه"},
    {"section": "integrity", "when": lambda d, a: d.get("after_10pm", 0) > 0,
     "fill": lambda d, a: {"n": d["after_10pm"]},
     "text": "{n} زيارة بعد 10 بالليل: اسأله شنو صار بيها"},
    # الاستحصال
    {"section": "collection", "when": lambda d, a: d.get("due", 0) > 0 and (d.get("collected_pct") or 0) < 50,
     "fill": lambda d, a: {"p": d.get("collected_pct") or 0},
     "text": "استحصل {p}% من المستحق: خليه يثبت موعد دفع بكل زيارة استحصال ما بيها قبض"},
    # الباقي عليه
    {"section": "owed", "when": lambda d, a: (d.get("overdue_pct") or 0) >= 50,
     "fill": lambda d, a: {"names": _names([x["name"] for x in d.get("top") or []])},
     "text": "أكثر من نص ديونه متأخرة: ابدي بأكبرها: {names}"},
    # المبيعات
    {"section": "sales", "when": lambda d, a: (d.get("returns_pct") or 0) > 25 and d.get("top_return_product"),
     "fill": lambda d, a: {"product": (d.get("top_return_product") or {}).get("name") or "—"},
     "text": "راجع مرتجع {product}"},
    {"section": "sales", "when": lambda d, a: d.get("target") and (d.get("target_pct") or 0) < 50,
     "fill": lambda d, a: {"p": d.get("target_pct") or 0},
     "text": "حقق {p}% من تاركت الفترة: ركز وياه على مواد التركيز بزبائن A و B"},
    # المتابعة
    {"section": "followup", "when": lambda d, a: d.get("planned_not_visited", 0) > 0,
     "fill": lambda d, a: {"n": d["planned_not_visited"], "names": _names(d.get("planned_not_visited_names") or [])},
     "text": "{n} زبون انضاف للخطة وما انزار: {names}"},
    # التصنيف والتغطية
    {"section": "coverage", "when": lambda d, a: d.get("a_not_visited_count", 0) > 0,
     "fill": lambda d, a: {"names": _names(d.get("a_not_visited") or [])},
     "text": "حطهم أول الخطة الأسبوعية: {names}"},
    # التقييم
    {"section": "score", "when": lambda d, a: d.get("dv_sessions", 0) == 0,
     "fill": lambda d, a: {"w": f"{d.get('dv_weight', 15):g}"},
     "text": "سوّي وياه دبل فيزيت، {w}% من علامته ضايعة"},
]


def tips_for(section: str, data: Dict, all_data: Dict[str, Dict]) -> List[str]:
    out = []
    for r in RULES:
        if r["section"] != section:
            continue
        when: Callable = r["when"]  # type: ignore[assignment]
        try:
            if not when(data, all_data):
                continue
            fill = r.get("fill")
            values = fill(data, all_data) if fill else {}  # type: ignore[operator]
            out.append(str(r["text"]).format(**values))
        except (KeyError, TypeError, ZeroDivisionError, ValueError):
            continue
    return out
