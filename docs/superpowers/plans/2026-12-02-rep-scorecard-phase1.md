# Rep Scorecard — Phase 1 (Monthly Scorecard) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A monthly 0–100 scorecard per sales rep: 4 pillars, area difficulty, collection gate, company settings with per-rep overrides, frozen month snapshots, and one unified warning. It lives on the «تقييم المندوبين» page.

**Architecture:**
- A pure scoring module (`services/scorecard_math.py`, pytest-tested) turns raw sub-scores into the card.
- `services/rep_scorecard.py` gathers the raw inputs for all reps of a month in one pass from existing data, stores closed months in `rep_scorecards`, and closes months from an in-app loop.
- `routers/rep_scorecard.py` serves the page.
- Frontend: a new first tab on `RepEvaluationPage`, plus the dashboard `WarningsCard` switched to the scorecard.

**Tech Stack:** FastAPI + async SQLAlchemy (backend `C:\Users\topne\OneDrive\Documents\GitHub\alphairaq`, branch main); React + TS + Tailwind RTL (frontend `C:\Users\topne\OneDrive\Documents\GitHub\atmos-export\app\frontend`, branch master).

**Spec:** `docs/superpowers/specs/2026-12-02-rep-scorecard-design.md` (Phase 1 and "Settings: company-wide, with per-rep overrides").

## Global Constraints

- **Pillar weights:** Commercial 50, Field 25, Double Visit 15, Integrity 10.
- **Sub-weights:**
  - Commercial: target 60 / focus 20 / collection 20.
  - Field: reach 40 / frequency 30 / adherence 30.
  - Integrity: gps 50 / shelf 25 / returns 25.
- **Status:**
  - Green ≥ 80, Yellow 65–79.9, Red < 65.
  - «بيانات غير كافية» when the present pillar weight is < 60.
  - Scientific reps are `excluded` («غير مشمول حالياً»).
- **Gate:** collection < 75 caps target and focus at 70.
- **Multipliers:** mature 1.0, developing 1.2, emerging 1.5. They apply to target, focus and reach before the cap at 100.
- **GPS radius:** 150 m. A visit with no GPS is a miss. A pharmacy with no known location is left out.
- **Shelf target:** 30 %. **Reach tiers:** A,B. **Close:** day 3 of the next month, Baghdad.
- **Overridable per rep only:**
  - all `w_*` and `sw_*` keys;
  - `gps_radius_m`, `shelf_target_pct`, `reach_tiers`, `gate_threshold`, `gate_cap`.
- **Company-only:**
  - `green_min`, `yellow_min`, the `mult_*` keys, `close_after_days`, `min_weight`;
  - all `pip_*` keys.
- A setting change affects the open month only. A closed row is never recomputed.
- **New tables** are created on first use (`create(checkfirst=True)`). No columns are added to existing tables.
- **Copy:** all UI text is Arabic, the page is RTL, and the status labels are exactly «ممتاز» / «يحتاج تدريب» / «خطة إنقاذ» / «بيانات غير كافية» / «غير مشمول حالياً».
- **Git:**
  - Never `git commit -a`. Stage explicit paths.
  - `tools/phenix_sync/*` must never be committed.
  - Nothing is pushed until the owner says «ثبت».
- **Permission rows:** never enabled for roles.
- **Checks:**
  - Typecheck with `npx tsc -p tsconfig.app.json --noEmit`. Only the 3 known DoctorVisitsPage errors are allowed.
  - Local harness: `bash <scratchpad>/restart_coaching.sh` (background), port 8000, fresh `harness60.db`.
    - Accounts: repa = rep 2 / `local_ra` / area 1; repb = rep 3 / `local_rb` / area 2; mgr = manager of rep 2; admin. The password is test1234.
  - `<scratchpad>` = `C:\Users\topne\AppData\Local\Temp\claude\bce3f1959b9fb133\fb7508ea-7b56-4111-a92d-99714640d866\scratchpad`.

## Review Focus

1. **A month with only a few days of data.** On day 1 of a month with no visits, the live card shows «بيانات غير كافية», never Red. (Task 3 test `test_day_one_insufficient`.)
2. **A rep with no areas, or areas with no A/B pharmacies.** Reach and frequency are left out, not 0. The multiplier is 1.0. (Task 4 test `rep_without_areas`.)
3. **The override scope.** A manager editing a rep who isn't in his team gets 403. He can't override a company-only key (422). (Task 2 tests.)
4. **A closed month stays frozen.** Changing a setting or adding an order after closing leaves its total unchanged. (Task 6 test `closed_month_frozen`.)
5. **Prod scale.** One month for all reps (~19 areas each, ~4,800 pharmacies) runs a bounded number of queries. There are no per-area or per-pharmacy loops with queries inside. (Task 4/5 code rule. The final review measures `/month` on the harness with 2,000 extra pharmacies in < 5 s.)

---

### Task 1: Pure scoring module

**Files:**
- Create: `services/scorecard_math.py`
- Test: `tests/test_scorecard_math.py` (create `tests/__init__.py` empty)

**Interfaces:**
- Produces:
  - `DEFAULTS: dict` with keys and values exactly as in Global Constraints:
    - `w_commercial, w_field, w_dv, w_integrity`
    - `sw_target, sw_focus, sw_collection`
    - `sw_reach, sw_frequency, sw_adherence`
    - `sw_gps, sw_shelf, sw_returns`
    - `green_min, yellow_min, gate_threshold, gate_cap`
    - `mult_mature, mult_developing, mult_emerging`
    - `gps_radius_m, shelf_target_pct, reach_tiers` (str `"A,B"`), `close_after_days`, `min_weight`
    - `pip_low_months` 2, `pip_low_total` 65, `pip_target_months` 3, `pip_target_pct` 60, `pip_days` 60
  - `OVERRIDABLE: frozenset[str]`
  - `PILLARS: dict[str, tuple[str, dict[str, str]]]` = commercial→(`w_commercial`, {target, focus, collection}); field→(`w_field`, {reach, frequency, adherence}); dv→(`w_dv`, {dv: none}); integrity→(`w_integrity`, {gps, shelf, returns}). dv has a single sub with weight 100.
  - `effective(company: dict, overrides: dict) -> dict`: overrides on non-overridable keys are ignored.
  - `validate(s: dict) -> list[str]`: Arabic errors. Pillar weights must sum to 100 («مجموع أوزان المحاور لازم يكون 100»). Each pillar's sub-weights must sum to 100. Thresholds must be in 0–100.
  - `gps_score(matched: int, total: int) -> float | None`
  - `shelf_score(with_count: int, visits: int, target_pct: float) -> float | None`
  - `returns_score(rate: float | None, company_rate: float | None) -> float | None`
  - `multiplier(levels: dict[int, str], accounts: dict[int, int], s: dict) -> float`
  - `score_card(raw: dict[str, float | None], mult: float, s: dict) -> dict` → `{"subs": {key: {"raw", "score"}}, "pillars": {name: {"score", "weight"}}, "total", "status", "gate_applied", "weight_present"}`. The status is one of `green | yellow | red | insufficient`. Scores are rounded to 1 decimal.
  - `closeable(year: int, month: int, today: date, s: dict) -> bool`

- [ ] **Step 1: Write the failing tests** (`tests/test_scorecard_math.py`)

```python
from datetime import date
from services.scorecard_math import DEFAULTS as D, score_card, gps_score, shelf_score, returns_score, multiplier, effective, validate, closeable

ALL = dict(target=100, focus=100, collection=100, reach=100, frequency=100, adherence=100, dv=100, gps=100, shelf=100, returns=100)

def test_full_marks():
    c = score_card(ALL, 1.0, D); assert c["total"] == 100 and c["status"] == "green"

def test_missing_focus_reweights_inside_pillar():
    c = score_card({**ALL, "target": 50, "focus": None}, 1.0, D)
    assert c["pillars"]["commercial"]["score"] == 62.5  # (50*60 + 100*20) / 80

def test_gate_caps_sales():
    c = score_card({**ALL, "collection": 70}, 1.0, D)
    assert c["gate_applied"] and c["subs"]["target"]["score"] == 70 and c["subs"]["focus"]["score"] == 70
    assert c["pillars"]["commercial"]["score"] == 70.0

def test_gate_skipped_without_collection_data():
    assert not score_card({**ALL, "collection": None}, 1.0, D)["gate_applied"]

def test_multiplier_then_cap():
    c = score_card({**ALL, "target": 70, "reach": 50}, 1.5, D)
    assert c["subs"]["target"]["score"] == 100 and c["subs"]["reach"]["score"] == 75

def test_insufficient_when_little_weight():
    raw = {k: None for k in ALL} | {"dv": 90}
    c = score_card(raw, 1.0, D); assert c["status"] == "insufficient" and c["weight_present"] == 15

def test_status_boundaries():
    for v, st in ((80, "green"), (79.9, "yellow"), (65, "yellow"), (64.9, "red")):
        assert score_card({k: v for k in ALL}, 1.0, D)["status"] == st

def test_small_scores():
    assert gps_score(0, 0) is None and gps_score(3, 4) == 75
    assert shelf_score(15, 100, 30) == 50 and shelf_score(40, 100, 30) == 100 and shelf_score(0, 0, 30) is None
    assert returns_score(1.0, 2.0) == 100 and returns_score(4.0, 2.0) == 0 and returns_score(3.0, 2.0) == 50
    assert returns_score(0, 0) == 100 and returns_score(1, 0) == 0 and returns_score(None, 2) is None

def test_multiplier_weighted_by_accounts():
    assert multiplier({1: "emerging", 2: "mature"}, {1: 30, 2: 10}, D) == 1.375
    assert multiplier({}, {}, D) == 1.0

def test_effective_ignores_company_only_keys():
    e = effective(D, {"w_commercial": 40, "w_field": 35, "green_min": 50})
    assert e["w_commercial"] == 40 and e["green_min"] == 80

def test_validate():
    assert any("100" in m for m in validate({**D, "w_commercial": 49}))
    assert validate(D) == []

def test_closeable_day_three():
    assert not closeable(2026, 11, date(2026, 12, 2), D) and closeable(2026, 11, date(2026, 12, 3), D)
```

- [ ] **Step 2: Run** `cd alphairaq && /c/Users/topne/alpha_test_venv/Scripts/python.exe -m pytest tests/test_scorecard_math.py -q`. Expected: FAIL (module not found).

- [ ] **Step 3: Implement `services/scorecard_math.py`.**
  - It has no DB imports.
  - Raw values are uncapped percentages.
  - Order of work: multiply target, focus and reach by `mult`; cap at 100; apply the gate when collection is not None and `< gate_threshold`; reweight the present subs, then the present pillars.
  - `returns_score`: when `company_rate` is 0 it returns 100 if rate is 0, else 0. Otherwise it is linear: rate ≤ company → 100, ≥ 2× company → 0.

- [ ] **Step 4: Run the same command.** Expected: all pass.

- [ ] **Step 5: Commit** `git add services/scorecard_math.py tests/__init__.py tests/test_scorecard_math.py && git commit -m "feat(scorecard): pure scoring module"`

---

### Task 2: Tables, settings, overrides, change log, area difficulty

**Files:**
- Create: `models/rep_scorecard.py`, `services/rep_scorecard.py` (settings part), `routers/rep_scorecard.py`
- Modify: `main.py` (include the router next to the reports router)
- Test: `<scratchpad>/scorecard_test.py` (HTTP, fresh harness; the same helpers as `reports_test.py`: `check`, `login`, `req`, `at`, sqlite `x`)

**Interfaces:**
- Consumes: Task 1 `DEFAULTS`, `OVERRIDABLE`, `effective`, `validate`.
- Produces:
  - Models:
    - `RepScorecards`: id, representative_id, month `"YYYY-MM"` (unique together), total, status, card_json, settings_json, computed_at, closed_at.
    - `RepScorecardSettings`: key (pk), value String.
    - `RepScorecardOverrides`: id, representative_id, key, value, set_by, set_at; unique (representative_id, key).
    - `RepScorecardSettingLog`: id, representative_id nullable (None = all), key, old, new, user_id, user_name, at.
    - `AreaDifficulty`: area_id pk, level in `mature|developing|emerging`, set_by, set_at.
  - Service:
    - `ensure_tables(db)`
    - `company_settings(db) -> dict`
    - `rep_overrides(db, rep_ids) -> dict[int, dict]`
    - `settings_for(db, rep_ids) -> dict[int, dict]` (effective)
  - Router `prefix="/api/v1/rep-scorecard"`, `PAGE = "rep_evaluation"`, viewer through `routers.coaching_insights._viewer` (team None = all):
    - `GET /settings?rep_id=` → `{"company", "overrides", "effective", "overridable": [...]}`
    - `PUT /settings` body `{"rep_id": int | None, "values": {key: value}}`:
      - rep_id None → admin only (`require_admin`);
      - rep → admin, or `can_edit` on the page with the rep in the team, else 403 «هذا المندوب ليس من فريقك»;
      - a non-overridable key for a rep → 422;
      - `validate(effective)` errors → 422 with the messages joined by « — »;
      - each changed key is written to the log.
    - `DELETE /settings/override?rep_id=&key=` → back to company (logged).
    - `GET /settings/log?rep_id=` (newest first, 100).
    - `GET /area-difficulty` → areas in the viewer's scope with level (default mature).
    - `PUT /area-difficulty` `{"area_id", "level"}`: admin or `can_edit`.

- [ ] **Step 1: Write the failing tests** in `scorecard_test.py`:
  - `GET /settings` as admin returns `effective["w_commercial"] == 50`.
  - As admin, `PUT {"rep_id": 2, "values": {"w_commercial": 40, "w_field": 35}}` → 200; then `GET ?rep_id=2` effective w_commercial 40 and company still 50.
  - `PUT {"rep_id": 2, "values": {"w_commercial": 45}}` → 422, and the message contains «100».
  - `PUT {"rep_id": 2, "values": {"green_min": 50}}` → 422.
  - Give mgr `can_edit` on rep_evaluation in sqlite. mgr `PUT` for rep 3 → 403; mgr `PUT` for rep 2 `{"shelf_target_pct": 20}` → 200.
  - repa `PUT` → 403.
  - The log has ≥ 3 rows for rep 2, the newest with key `shelf_target_pct`, old «30» new «20».
  - `DELETE /settings/override?rep_id=2&key=w_commercial` → 422, because 50 + 35 + 15 + 10 ≠ 100.
  - `PUT {"rep_id": 2, "values": {"w_commercial": null, "w_field": null}}` (null = remove the override) → 200, and effective `w_commercial` is back to 50.
  - Area difficulty: admin `PUT {"area_id": 1, "level": "emerging"}` → `GET` shows area 1 emerging and area 2 mature.

- [ ] **Step 2: Run** `bash <scratchpad>/restart_coaching.sh` (background), then `python -X utf8 <scratchpad>/scorecard_test.py`. Expected: FAIL (404 on `/rep-scorecard/settings`).
- [ ] **Step 3: Implement** the models, the settings service and the endpoints above. `PUT` null value = remove the override. A DELETE that would leave an invalid effective set → 422.
- [ ] **Step 4: Rerun** on a fresh harness. Expected: all PASS.
- [ ] **Step 5: Commit** `git add models/rep_scorecard.py services/rep_scorecard.py routers/rep_scorecard.py main.py && git commit -m "feat(scorecard): settings, per-rep overrides, log, area difficulty"`

---

### Task 3: Card assembly + Commercial pillar + live month endpoint

**Files:** Modify `services/rep_scorecard.py`, `routers/rep_scorecard.py`. Test: `<scratchpad>/scorecard_test.py`.

**Interfaces:**
- Consumes:
  - `coaching_insights.month_achievement(db, y, m)` → `reps[rid]["target_pct"]`, `products[pid][rid]` (% of qty target), `qty_targets[rid][pid]`;
  - `routers.reports._appointments_kept(db, rep, first, last)` → `{"due", "kept", "pct"}`;
  - Task 1 `score_card`, `multiplier`; Task 2 `settings_for`.
- Produces:
  - `async def compute_month(db, year: int, month: int, rep_ids: list[int] | None, today: date) -> dict[int, dict]`. Each card is `score_card(...)` + `{"representative_id", "rep_name", "role", "month", "inputs": {...raw numbers per sub...}, "multiplier", "overridden": bool, "live": True}`. A scientific rep gets `{"status": "excluded"}` and no pillars.
  - `GET /month?month=YYYY-MM` → `{"month", "closed": bool, "reps": [card]}` (team-scoped), sorted by total ascending, with `insufficient` and `excluded` last.
  - Commercial raw values:
    - **target** = `target_pct` (None when there is no target).
    - **focus** = value-weighted % over the rep's qty-target products: Σ(pct_p × qty_p × price_p) ÷ Σ(qty_p × price_p). None when there are none.
    - **collection** = `_appointments_kept.pct` (None when there are no due appointments).
  - `inputs.commercial` keeps `target_amount`, `net_sales`, `products` [{id, name, pct}], `appointments` {due, kept}.

- [ ] **Step 1: Failing tests.**
  - Seed in sqlite: products 1 and 2 price 10,000 and 20,000.
  - Seed rep 2 overall target 1,000,000 for this month, and qty targets product 1 = 10 and product 2 = 10. The derived target is 300,000 and it wins, as on the Target page.
  - Seed printed orders this month for rep 2: product 1 × 5, product 2 × 10. Net is 250,000.
  - Seed 4 past collection appointments for rep 2, 3 met by payments.
  - Tests:
    - `commercial`: rep 2 `subs.target.raw == 83.3` (250k/300k); `subs.focus.raw == 83.3` ((50×100k + 100×200k)/300k); `subs.collection.raw == 75.0`; `gate_applied is False`.
    - `test_gate_live`: set rep 2's `gate_threshold` override to 80 → `gate_applied` and `subs.target.score == 70`.
    - `test_day_one_insufficient`: `GET /month` for next month (no data) → rep 3 status `insufficient`.
    - Scope: mgr sees only rep 2; repa → 403.
- [ ] **Step 2: Run** on a fresh harness. Expected: FAIL (404 `/rep-scorecard/month`).
- [ ] **Step 3: Implement** `compute_month` with the commercial pillar, then pass field/dv/integrity raws as None for now. Use one `month_achievement` call per month; never call it per rep.
- [ ] **Step 4: Rerun.** Expected: PASS.
- [ ] **Step 5: Commit** `git add services/rep_scorecard.py routers/rep_scorecard.py && git commit -m "feat(scorecard): live month card with commercial pillar"`

---

### Task 4: Field pillar + territory multiplier

**Files:** Modify `services/rep_scorecard.py`. Test: `<scratchpad>/scorecard_test.py`.

**Interfaces:**
- Consumes:
  - `cycle_plan.territory_accounts(db, area_ids)`, `cycle_plan.get_settings` (`freq_A/B/C`), `cycle_plan.required_per_month`;
  - `customer_classification.pharmacy_auto(db, today, credit)`, `classify(db, "pharmacy", ids, today, credit, auto)` → `{pid: {"tier", ...}}`;
  - `cycle_day.month_adherence(db, rep_id, rep_user_id, first, last)` → `adherence_pct`, `planned`;
  - the rep's areas via `routers.reports._areas_for_reps`.
- Produces:
  - Field raw values:
    - **reach** = visited targeted ÷ targeted × 100;
    - **frequency** = Σ min(visits, required) ÷ Σ required × 100;
    - **adherence** = `adherence_pct`, or 0 when the rep had no plan at all in the month.
  - Targeted = pharmacies in the rep's areas whose tier is in the rep's effective `reach_tiers`.
  - Visits: the rep's `pharmacy_visit` logs in the month, by pharmacy. Read once for all reps (`Activity_logs.user_id.in_(...)`), not with `rep_visits` per rep.
  - Multiplier: `multiplier(levels of his areas, targeted count per area, s)`.
  - `inputs.field` = {targeted, visited, required, done, planned, adherence_pct, areas: [{id, name, level, accounts}]}.
  - `classify` runs once per month for the union of all reps' pharmacies.

- [ ] **Step 1: Failing tests.**
  - Seed rep 2's area 1 with 4 pharmacies. Force tiers through the manual override table `customer_classifications`: 2 A and 2 C.
  - Seed visits this month: A1 × 3, A2 × 1, C1 × 1.
  - Seed 5 plan items this month, 4 done.
  - Tests:
    - `field`: `reach.raw == 100`; `frequency.raw == 66.7` ((3+1)/6); `adherence.raw == 80`.
    - `multiplier_applied`: set area 1 to `developing` → `reach.score == 100` (capped); `multiplier == 1.2`.
    - `reach_tiers_override`: rep 2 `reach_tiers` "A,B,C" → `reach.raw == 75` (3 of 4).
    - `rep_without_areas`: remove rep 3's areas → reach and frequency raw None, multiplier 1.0, adherence 0.
- [ ] **Step 2: Run.** Expected: FAIL (the field subs are None).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Rerun.** Expected: PASS, and Task 3 tests still pass.
- [ ] **Step 5: Commit** `git add services/rep_scorecard.py && git commit -m "feat(scorecard): field pillar and area difficulty multiplier"`

---

### Task 5: Double Visit + Integrity pillars

**Files:** Modify `services/rep_scorecard.py`. Test: `<scratchpad>/scorecard_test.py`.

**Interfaces:**
- Consumes:
  - `Coaching_sessions` (`representative_id`, `session_date`, `status` in `coaching_insights.DONE_STATUSES`, `overall_pct`);
  - `Customer_locations` (pharmacy_id, latitude, longitude);
  - `Activity_logs` latitude/longitude;
  - `Shelf_counts.activity_log_id`;
  - `report_signals.Snapshot.load` + `returns_rates(db, base, last_day, {**report_settings, "returns_window_days": days_in_month})` → `reps[rid]["rate"]`, `company_rate`;
  - `cycle_day.distance_m(a, b)`.
- Produces:
  - **dv** = the mean `overall_pct` of the month's done sessions; else the latest done session within 60 days before the month end; else None. `inputs.dv` = {sessions, from_month: bool, coaching_effect}. `coaching_effect` comes from `coaching_insights._warnings_for(db, [rid], today)[rid]` and is relabelled in the UI only.
  - **gps** = `gps_score(matched, total)` over the month's pharmacy visits whose pharmacy has a location. A visit with null lat/lng counts as a miss.
  - **shelf** = `shelf_score(visits having ≥ 1 shelf count, visits, shelf_target_pct)`.
  - **returns** = `returns_score(rate, company_rate)`.
  - `inputs.integrity` = {gps_total, gps_matched, misses: [{date, pharmacy, distance_m}] (max 20), shelf_visits, visits, returns_rate, company_rate}.

- [ ] **Step 1: Failing tests.**
  - Seed:
    - 2 done sessions for rep 2 this month with overall_pct 70 and 90;
    - locations for A1 and A2;
    - A1's 3 visits: 2 at the location, 1 about 500 m away;
    - A2's visit with no GPS;
    - shelf counts on 1 of rep 2's 5 visits.
  - Tests:
    - `dv`: `dv.raw == 80`.
    - `gps`: `gps.raw == 50` (2 of 4).
    - `shelf`: `shelf.raw == 66.7` (20 % ÷ 30 %).
    - `gps_radius_override`: rep 2 `gps_radius_m` 600 → `gps.raw == 75`.
    - `dv_fallback`: rep 3 with one done session last month at 60 → `dv.raw == 60`, `from_month is False`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** Read sessions, locations, logs and shelf counts with one query each for all reps.
- [ ] **Step 4: Rerun.** Expected: PASS, and all earlier tests still pass.
- [ ] **Step 5: Commit** `git add services/rep_scorecard.py && git commit -m "feat(scorecard): double visit and integrity pillars"`

---

### Task 6: Month snapshots, closing loop, rep history

**Files:** Modify `services/rep_scorecard.py`, `routers/rep_scorecard.py`, `main.py`; modify `<scratchpad>/restart_coaching.sh` (add `SCORECARD_JOB=0`). Test: `<scratchpad>/scorecard_test.py`.

**Interfaces:**
- Produces:
  - `async def close_month(db, year, month, today) -> int`: writes one `RepScorecards` row per sales rep that has no row for that month. The row holds the card with `live: False`, `settings_json` = the rep's effective settings, and `closed_at`. Returns the rows written. Existing rows are never touched.
  - `async def run_closing(db, today)`: closes the previous month when `closeable(...)`.
  - `async def loop(session_maker, first_delay=90, every=3600)`: started in the `main.py` lifespan unless `SCORECARD_JOB=0`, the same pattern as `report_engine.loop`.
  - `GET /month` for a month with rows → those rows (`closed: True`). Otherwise it computes live.
  - `POST /close?month=YYYY-MM` (admin): closes that month if it is closeable. A month that isn't closeable → 422 «الشهر لسه ما انقفل».
  - `GET /reps/{rep_id}?months=6` → `{"current": live card, "history": [closed rows newest first]}`. Team-scoped, otherwise 403.

- [ ] **Step 1: Failing tests.**
  - `close_past`: admin `POST /close?month=<last month>` → 200 and `written ≥ 2`. `GET /month?month=<last month>` → `closed` true.
  - `closed_month_frozen`: after closing, insert a printed order dated last month for rep 2 and change rep 2's `w_commercial`/`w_field` override. The closed total is unchanged.
  - `close_current_refused`: `POST /close?month=<this month>` → 422.
  - `history`: `GET /reps/2` has `history[0].month == <last month>`.
  - mgr `GET /reps/3` → 403.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Rerun.** Expected: PASS. Also restart the harness *without* `SCORECARD_JOB=0` once and confirm the log shows no traceback from the loop within 2 minutes.
- [ ] **Step 5: Commit** `git add services/rep_scorecard.py routers/rep_scorecard.py main.py && git commit -m "feat(scorecard): frozen month snapshots and closing job"`

---

### Task 7: New Double Visit criteria + options seeding by key

**Files:** Modify `models/coaching.py` (`_CRITERIA`), `routers/coaching.py` (`_load_options`). Test: `<scratchpad>/scorecard_test.py`, plus rerun `<scratchpad>/coaching_api_test.py`.

**Interfaces:**
- Produces:
  - `_CRITERIA` gains `("opening", "الافتتاح")`, `("product_knowledge", "المعرفة العلمية بالمادة")`, `("objections", "الرد على الاعتراضات")`, inserted after `prep`. They therefore join `strength` and `development` too.
  - `_load_options` adds every `(kind, key)` of `DEFAULT_OPTIONS` that has no row (an inactive row counts as present).

- [ ] **Step 1: Failing tests.**
  - On a fresh harness, as admin, first `PUT /coaching/options` for `criterion` with the 5 old keys. This simulates a prod DB that already holds options.
  - Then `GET /coaching/options` → `criterion` has 8 active keys, including `objections`.
  - Then deactivate `opening` and `GET` again → `opening` is not re-activated.
- [ ] **Step 2: Run.** Expected: FAIL (5 keys).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Rerun** `scorecard_test.py` and `coaching_api_test.py`. Expected: PASS, apart from the known day-of-month cases noted in memory.
  - Fix any test there that sends exactly the 5 old criteria scores, so that it sends all active criteria.
- [ ] **Step 5: Commit** `git add models/coaching.py routers/coaching.py && git commit -m "feat(coaching): opening, product knowledge and objections criteria"`

---

### Task 8: Unified warnings endpoint

**Files:** Modify `routers/rep_scorecard.py`. Test: `<scratchpad>/scorecard_test.py`.

**Interfaces:**
- Produces `GET /warnings` → `[{"representative_id", "rep_name", "manager_name", "status", "total", "month", "live"}]`, team-scoped:
  - Red and Yellow reps of the **latest closed month**;
  - plus the live month's Red reps with `live: true`.
  - Sorted red first, then by total.
- The old `/coaching/insights/warnings` endpoint stays and the frontend stops using it.

- [ ] **Step 1: Failing test.** With last month closed and rep 2's closed status set to red in sqlite (`UPDATE rep_scorecards SET status='red', total=50`), `GET /warnings` as admin contains rep 2 with `live` false. mgr does not see rep 3.
- [ ] **Step 2: Run.** Expected: FAIL (404).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Rerun.** Expected: PASS.
- [ ] **Step 5: Commit** `git add routers/rep_scorecard.py && git commit -m "feat(scorecard): unified warnings"`

---

### Task 9: Frontend — scorecard tab and rep drawer

**Files** (under `app/frontend/src`):
- Create: `api/scorecardApi.ts`, `components/scorecard/ScorecardTab.tsx`, `components/scorecard/ScorecardDrawer.tsx`
- Modify: `pages/RepEvaluationPage.tsx`

**Interfaces:**
- Consumes the Task 3/6/8 endpoints.
- Produces:
  - `scorecardApi` with:
    - `month(m)`, `rep(id)`
    - `settings(repId?)`, `saveSettings(repId | null, values)`, `log(repId?)`
    - `areas()`, `setArea(id, level)`
    - `close(m)`, `warnings()`
    - types `Card`, `Status`
  - `STATUS_STYLE: Record<Status, {label, cls}>` exported from `ScorecardTab.tsx`, with labels exactly as in Global Constraints.

- [ ] **Step 1: Implement.**
  - The page tab list becomes `scorecard` «البطاقة الشهرية» (default), `reps`, `managers`.
  - The tab has:
    - a month input («الشهر الحالي (مؤقت)» badge when live);
    - one row per rep: name, total, status chip, 4 thin bars (pillar score), an arrow vs the previous closed month, and a «إعدادات خاصة» chip when `overridden`.
  - The drawer (Dialog) shows each pillar with each sub-score's raw input text, for example:
    - «زار 42 من 120 صيدلية (A,B)»;
    - «المبيعات 250,000 من 300,000»;
    - «التزم بـ 3 من 4 مواعيد»;
    - «زيارات بعيدة عن موقع الصيدلية: …».
  - The drawer also shows the multiplier with its areas, «تم تطبيق شرط التحصيل» when the gate applies, the missing-data note, the 6-month history, and «أثر التدريب» from `inputs.dv.coaching_effect`.
- [ ] **Step 2: Verify.**
  - `npx tsc -p tsconfig.app.json --noEmit` → only the 3 known errors.
  - Browser on `alpha-group-frontend-local` (port 5174) against the seeded harness: the tab lists reps 2 and 3, the drawer numbers match the Task 3–5 seed, and the 400 px width has no horizontal scroll.
- [ ] **Step 3: Commit** (frontend repo) `git add src/api/scorecardApi.ts src/components/scorecard src/pages/RepEvaluationPage.tsx && git commit -m "feat(scorecard): monthly scorecard tab"`

---

### Task 10: Frontend — settings dialog, area difficulty, dashboard warning, relabel

**Files:**
- Create: `components/scorecard/ScorecardSettingsDialog.tsx`, `components/scorecard/AreaDifficultyDialog.tsx`
- Modify: `components/coaching/WarningsCard.tsx`, `pages/RepEvaluationPage.tsx` (`LEVEL_STYLE` labels), `components/scorecard/ScorecardTab.tsx`

**Interfaces:** consumes `scorecardApi` (Task 9).

- [ ] **Step 1: Implement.**
  - **Settings dialog:**
    - a scope select «كل المندوبين» or a rep;
    - fields grouped by pillar;
    - for a rep, each overridable field shows «(العام: X)», is highlighted when overridden, and has «↺ رجّع للعام» (sends null);
    - company-only fields are shown read-only for a rep;
    - the save error shows the server message;
    - a «سجل التغييرات» list at the bottom.
  - Buttons: settings for the admin, or for `canEdit('rep_evaluation')` with the rep scope only. Area difficulty for the admin or `canEdit`.
  - **`WarningsCard`:**
    - reads `scorecardApi.warnings()`;
    - title «تنبيهات تقييم المندوبين»;
    - each row: rep, status chip, total, month or «الشهر الحالي»;
    - a click opens `/rep-evaluation`.
  - **`LEVEL_STYLE` relabel:** first → «لم يتحسّن بعد 30 يوم»; final → «لم يتحسّن بعد 60 يوم». The colours stay. The old wording «إنذار» disappears from the page.
- [ ] **Step 2: Verify.**
  - tsc as in Task 9.
  - In the browser, as admin:
    - set rep 2 `w_commercial` 40 alone → the error with «100» is shown;
    - set 40/35 → the row shows «إعدادات خاصة» and the total changes;
    - «↺» restores the value.
  - As mgr: the scope offers rep 2 only.
  - The dashboard shows the warning card with the seeded red rep.
- [ ] **Step 3: Commit** `git add src/components/scorecard src/components/coaching/WarningsCard.tsx src/pages/RepEvaluationPage.tsx && git commit -m "feat(scorecard): settings, area difficulty, unified dashboard warning"`

---

After Task 10: the final whole-branch review (per the executing skill), `git show --stat` on every commit to confirm that no `tools/phenix_sync` file is included, and the memory update. Nothing is pushed until «ثبت».
