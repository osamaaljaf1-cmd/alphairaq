# Rep Scorecard — Phase 2 (Manager Advisor, Skill vs Will) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Classify each sales rep into the spec's four cases (credit risk, skill gap, will/burnout, territory mismanagement), with the numbers behind each and one action button, on a new tab «مستشار المدير».

**Architecture:**
- A pure `advise(metrics, settings)` in `services/scorecard_math.py` (pytest).
- `services/rep_scorecard.advisor(...)` gathers the metrics from the phase-1 card plus a few extra reads, and is served at `GET /rep-scorecard/advisor`.
- The frontend tab reuses the existing Coaching Plan API and links for the buttons.

**Tech Stack:** as phase 1 (FastAPI + async SQLAlchemy; React + TS + Tailwind RTL).

**Spec:** `docs/superpowers/specs/2026-12-02-rep-scorecard-design.md`, section "Phase 2 — Manager advisor". Phase 1 plan: `2026-12-02-rep-scorecard-phase1.md`; its Global Constraints apply here too.

## Global Constraints

- The threshold settings are company-only (admin), with these defaults:
  - `adv_credit_target` 90, `adv_credit_collection` 75, `adv_credit_share` 30;
  - `adv_skill_adherence` 80, `adv_skill_visits` 80, `adv_skill_target` 70, `adv_skill_dv` 60, `adv_skill_noresult` 60;
  - `adv_will_history` 75, `adv_will_drop` 20;
  - `adv_territory_a` 60.
- Case order (the first match is primary): `credit`, `skill`, `will`, `territory`.
- Labels:
  - credit → «خطر ائتماني»;
  - skill → «فجوة مهارة»;
  - will → «تراجع الدافع»;
  - territory → «سوء إدارة المنطقة»;
  - no case → «لا توجد ملاحظة».
- Recommendations:
  - credit → «شدّد سقف الائتمان واربط الحافز بالتحصيل»;
  - skill → «Double Visit بدور نموذج عملي على الإغلاق»;
  - will → «جلسة فردية وتحدي قصير»;
  - territory → «فعّل Auto-Fill بالـ Cycle Plan وراجع الأسبوع».
- The open month uses the phase-1 pro-rata target (the card's `subs.target.raw`, before the area multiplier). A past month uses its full-month numbers.

## Review Focus

1. **A rep with no plan, or no closed history.** «تراجع الدافع» never fires without a plan this month and 3 closed months (`advise` test).
2. **No sales this month.** The bonus-not-paying share is None, not 0 (`advise` test + `t10`).
3. **No Double Visit with scores.** `dv_close` is None and the skill case can still fire on «visits without result» (`advise` test).
4. **The manager's team scope** on `/advisor` (`t10`).
5. **An early month** (first week): the tab shows «قراءة أولية» (UI).

---

### Task 1: `advise` + threshold settings (pure)

**Files:** Modify `services/scorecard_math.py`, `tests/test_scorecard_math.py`.

**Interfaces:**
- `ADVISOR_KEYS` (the 11 `adv_*` keys) is added to `DEFAULTS`. It is not in `OVERRIDABLE`, and `validate` keeps each value in 0–100.
- `CASES = ("credit", "skill", "will", "territory")`.
- `advise(m: dict, s: dict) -> list[str]`. The metric keys of `m`: `target`, `collection`, `bnp_share`, `adherence` (None = no plan), `visits_pct`, `dv_close`, `no_result`, `hist_mean`, `hist_adherence`, `a_reach`, `c_reach`.
- The rules are exactly as the spec states them, with the settings above:
  - credit: `target ≥ t` and (`collection < c` or `bnp_share ≥ sh`);
  - skill: `adherence ≥ a` and `visits_pct ≥ v` and `target < tt` and (`dv_close < d` or `no_result ≥ n`);
  - will: `hist_mean ≥ h`, and `adherence` is not None and ≤ `hist_adherence − drop`;
  - territory: `a_reach < ta` and `c_reach > a_reach`.
- Any None operand makes that comparison false.

- [ ] Step 1: Tests:
  - `test_advise_credit_by_collection`;
  - `test_advise_credit_by_bnp_share`;
  - `test_advise_skill_by_dv`;
  - `test_advise_skill_by_no_result_without_dv`;
  - `test_advise_will_needs_plan_and_history` (no plan → no will; hist None → no will; 80 hist, adh 85 → 60 → will);
  - `test_advise_territory`;
  - `test_advise_order_and_none` (several cases → credit first; all None → []);
  - `test_adv_keys_company_only` (`effective(D, {"adv_skill_dv": 10})["adv_skill_dv"] == 60`).
- [ ] Step 2: Run → FAIL (import).
- [ ] Step 3: Implement.
- [ ] Step 4: Run → PASS.
- [ ] Step 5: Commit.

### Task 2: Advisor metrics + `GET /rep-scorecard/advisor`

**Files:** Modify `services/rep_scorecard.py`, `routers/rep_scorecard.py`. Test: `<scratchpad>/scorecard_test.py` section `t10`.

**Interfaces:**
- `_field` inputs gain `by_tier: {"A"|"B"|"C": {"accounts", "visited"}}` over all of the rep's pharmacies.
- `async def advisor(db, year, month, rep_ids, today) -> list[dict]`. Each row: `{representative_id, rep_name, manager_name, cases, primary, metrics, live, month}`. Metrics come from:
  - **target** = `card.subs.target.raw`; **collection** = `card.subs.collection.raw`;
  - **adherence** = `field.adherence_pct` when `planned`, else None;
  - **visits_pct** = the month's pharmacy visits ÷ (`cycle_day.daily_target` × elapsed working days, Sat–Thu, up to min(today, month end)) × 100;
  - **bnp_share** = the rep's printed sales of the month to pharmacies with an open (`status != 'closed'`) `buying_not_paying` smart alert ÷ his printed sales × 100. None without sales;
  - **dv_close** = the min of the `closing` and `negotiation` means (1–5 → ×20) over the counted, scanned, non-model visits of his latest done session within 60 days of the month end;
  - **no_result** = `routers.reports._no_result(...).pct` with the report setting `no_result_days`;
  - **hist_mean / hist_adherence** = the means over the 3 closed months before this month. Months that are `insufficient` or `excluded` don't count, and fewer than 3 → None. Adherence counts only months where the rep `planned` > 0.
  - **a_reach / c_reach** = from `by_tier`.
- `GET /rep-scorecard/advisor?month=` (team scope; reps → 403). Sorted by primary case in the order above, with «no case» last.

- [ ] Step 1: `t10` tests (June seed):
  - metrics for rep 2: `target == 80.0`, `collection == 75.0`, `a_reach == 100`, `c_reach == 50`;
  - `bnp_share == 100` after inserting an open `buying_not_paying` alert on pharmacy 1;
  - `cases == []` by default;
  - after admin `PUT /settings {"rep_id": None, "values": {"adv_credit_target": 70}}` → `primary == "credit"`;
  - mgr sees rep 2 only;
  - repa → 403.
- [ ] Step 2: Run → FAIL (404).
- [ ] Step 3: Implement.
- [ ] Step 4: Run t2..t10 → PASS.
- [ ] Step 5: Commit.

### Task 3: Frontend tab «مستشار المدير» + threshold settings

**Files:**
- Create: `components/scorecard/AdvisorTab.tsx`
- Modify: `api/scorecardApi.ts` (`advisor(month)`, type `AdvisorRow`), `pages/RepEvaluationPage.tsx` (4th tab), `components/scorecard/ScorecardSettingsDialog.tsx` (group «مستشار المدير», company-only)

**Behaviour:**
- One card per rep: the primary case chip and its recommendation, the other matched cases as small chips, and the numbers behind the primary case.
- Buttons:
  - skill → a small dialog (date, default the next working day) that calls `coachingApi.addPlan({plan_date, representative_id, visit_reason: 'low_target', focus: ['closing', 'negotiation'], note: 'Double Visit بدور نموذج عملي على الإغلاق — من مستشار المدير'})`. A 409 shows its message;
  - will → `/campaigns`;
  - credit → `/reports`;
  - territory → `/cycle-plan`.
- «قراءة أولية — أول أسبوع بالشهر» when the month is current and day ≤ 7.

- [ ] Step 1: Implement.
- [ ] Step 2: Verify with `fe_tsc.sh`, then in the browser as harness admin: June shows rep 2 with «خطر ائتماني» after the t10 setting; the skill button adds a plan entry.
- [ ] Step 3: Commit (frontend).
