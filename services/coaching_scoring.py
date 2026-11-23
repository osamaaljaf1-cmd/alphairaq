"""Scores of a double-visit day. Every rating is 1-5; a percentage is the mean / 5 * 100.

Visits where the manager made the call himself (manager_role "model") are shown but do not count
toward the rep's score. The day-level route/time rating counts as one more value in the overall."""
from typing import Iterable, Optional

ROUTE_TIME_KEY = "route_time"


def score_pct(values: Iterable[int]) -> Optional[float]:
    values = [v for v in values if v is not None]
    if not values:
        return None
    return round(sum(values) / len(values) / 5 * 100, 1)


def summarize(visits: list[dict], route_time_score: Optional[int], criteria: list[str]) -> dict:
    counted = [v for v in visits if v.get("manager_role") != "model" and v.get("scores")]
    per_criterion: dict[str, Optional[float]] = {}
    all_values: list[int] = []
    for key in criteria:
        vals = [v["scores"][key] for v in counted if isinstance(v["scores"].get(key), int)]
        all_values += vals
        per_criterion[key] = round(sum(vals) / len(vals), 2) if vals else None
    if route_time_score is not None:
        all_values.append(route_time_score)

    ranked = [(k, a) for k, a in per_criterion.items() if a is not None]
    if route_time_score is not None:
        ranked.append((ROUTE_TIME_KEY, float(route_time_score)))
    top = lowest = None
    if ranked:
        top = max(ranked, key=lambda kv: kv[1])[0]  # max/min keep the first on ties = criteria order
        lowest = min(ranked, key=lambda kv: kv[1])[0]
    return {
        "overall_pct": score_pct(all_values),
        "per_criterion": per_criterion,
        "route_time": route_time_score,
        "top": top,
        "lowest": lowest,
        "counted_visits": len(counted),
    }
