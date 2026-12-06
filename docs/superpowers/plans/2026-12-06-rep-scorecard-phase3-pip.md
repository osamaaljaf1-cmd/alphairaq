# Rep Scorecard — Phase 3 (PIP + Termination Justification Report) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a closed month triggers the owner's rules, the system opens a draft 60-day rescue plan (PIP). The manager edits and activates it, records weekly checkpoints, and signs it; the rep signs and acknowledges. At the end the manager confirms passed or failed. A failed PIP has a printable, evidence-only termination justification report.

**Architecture:**
- Pure trigger and result rules sit in `services/scorecard_math.py` (pytest).
- The PIP lifecycle lives in a new `services/rep_pip.py`. Its routes are added to the existing `routers/rep_scorecard.py` (prefix `/api/v1/rep-scorecard`).
- Bell notices reuse `OrderEvents`.
- The frontend has three parts:
  - a «خطط الإنقاذ» tab on `RepEvaluationPage` for managers;
  - a `/my-pip` page plus a dashboard card for the rep;
  - a print page for the report.

**Tech Stack:** FastAPI + async SQLAlchemy (SQLite harness, Postgres prod) in `C:\Users\topne\OneDrive\Documents\GitHub\alphairaq` (branch main). React 18 + TS + Tailwind, RTL, in `C:\Users\topne\OneDrive\Documents\GitHub\atmos-export\app\frontend` (branch master; run git there).

**Spec:** `docs/superpowers/specs/2026-12-02-rep-scorecard-design.md`, section "Phase 3 — PIP and termination justification". Phases 1–2 are already built; read `services/rep_scorecard.py`, `services/scorecard_math.py` and `routers/rep_scorecard.py` first.

## Global Constraints

- **Git:**
  - NEVER `git commit -a` / `-am`: stage explicit paths.
  - `tools/phenix_sync/*` is always modified and must never be staged or committed.
  - NEVER push.
  - End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **Database:** new tables are created on first use (`Model.__table__.create(conn, checkfirst=True)`, like `services/rep_scorecard.ensure_tables`). Never add columns to existing tables.
- **UI copy:** Arabic, RTL. Statuses:
  - draft «مسودة»
  - active «فعّالة»
  - passed «نجح»
  - failed «لم ينجح»
  - cancelled «ملغاة»
- **PIP settings:** company-only keys already in `DEFAULTS`: `pip_low_months` 2, `pip_low_total` 65, `pip_target_months` 3, `pip_target_pct` 60, `pip_days` 60. Read them with `services.rep_scorecard.company_settings(db)`.
- **Triggers** use closed months only (`rep_scorecards` rows). A month with status `insufficient` or `excluded` never counts and breaks the run. Months must be consecutive calendar months, newest first, and the run starts at the month just closed.
- **One open PIP per rep** (draft or active). A new trigger while one is open only adds its months to that PIP's `trigger_json["months"]` (no duplicates).
- **Nothing starts by itself:** a trigger makes a **draft**. Only a manager (`can_edit` on `rep_evaluation` with the rep in his team) or the admin activates it.
- **The rep:**
  - sees only his own PIPs (`Representatives.user_id == current_user.id`), never other reps' data;
  - sees nothing while a PIP is still a draft.
- **The report:**
  - only for `failed` PIPs; admin, or a manager with the rep in his team;
  - for missing data (samples, bonus promises) it shows exactly «لا توجد بيانات بالنظام»;
  - its last line is exactly «هذا التقرير يعرض بيانات النظام فقط؛ قرار الإيقاف للإدارة».
- **Bell notices** use `OrderEvents(target_user_id, kind, order_id=pip.id, message)`. Call `routers.order_deliveries.ensure_tables(db)` before inserting. Kinds:
  - `pip_draft` goes to the rep's responsible manager and every admin user;
  - `pip` goes to the rep.
- **Harness and tests:**
  - Scratchpad: `S=C:\Users\topne\AppData\Local\Temp\claude\bce3f1959b9fb133\fb7508ea-7b56-4111-a92d-99714640d866\scratchpad`.
  - Backend HTTP tests are added as new sections of `$S\scorecard_test.py` and reuse its helpers (`check`, `req`, `call`, `x` sqlite, `adm`/`mgr`/`repa` logins, `M="2026-06"`, `seed_commercial()`, `grant_manager_edit()`).
  - Run with `bash $S/sc_fresh.sh <sections>`. It starts a fresh harness DB on :8000 and runs; success prints `ALL PASS`.
  - Harness users: admin; mgr (manager of rep 2); repa = rep 2 (`local_ra`); repb = rep 3 (`local_rb`). The password is test1234 (local test only).
  - Pure tests: `cd alphairaq && /c/Users/topne/alpha_test_venv/Scripts/python.exe -m pytest tests/test_scorecard_math.py -q`.
  - Frontend check: `bash $S/fe_tsc.sh` must print `other than DoctorVisitsPage: 0`.

## Review Focus

1. **A rep with no user_id or no manager:** the draft is still created, and only the admins are notified (`t11 no_manager_rep`).
2. **Activating twice or editing a non-draft:** 409 «الخطة مو مسودة» (`t11`).
3. **Closing before `ends_on`:** 422 «الخطة بعدها ما خلصت» (`t11`).
4. **A rep opening another rep's PIP id:** 404 (`t12`).
5. **A report on a non-failed PIP:** 409 (`t13`).

---

### Task 1: Trigger and result rules (pure)

**Files:** Modify `services/scorecard_math.py`, `tests/test_scorecard_math.py`.

**Interfaces — Produces:**
- `pip_trigger(history: list[dict], s: dict) -> dict | None`. `history` holds closed months newest first: `{"month": "YYYY-MM", "status": str, "total": float|None, "target": float|None}`. It returns `{"rule": "low_total"|"low_target", "months": [...newest first], "values": [...]}` or None. `low_total` is checked first.
- `pip_result(numbers: dict, goals: dict) -> str`. `numbers = {"total", "target"}`, `goals = {"min_total", "min_target"}`. It returns `"passed"` only if both numbers are present and each is ≥ its goal, else `"failed"`.
- `months_consecutive(months: list[str]) -> bool` (newest first, each the calendar month before the previous).

- [ ] **Step 1: Tests**
  - `test_pip_low_total_two_months`: `[06 red 50, 05 red 60]` → `rule == "low_total"`, `months == ["2026-06", "2026-05"]`.
  - `test_pip_needs_consecutive`: `[06 red 50, 04 red 50]` → None.
  - `test_pip_insufficient_breaks`: `[06 red 50, 05 insufficient 20]` → None.
  - `test_pip_low_target_three_months`: totals 70 (yellow), targets 50, 55, 40 over 06/05/04 → `low_target`.
  - `test_pip_target_none_never_counts`: one target None → None.
  - `test_pip_year_boundary`: `["2027-01", "2026-12"]` is consecutive.
  - `test_pip_result`: `({"total": 66, "target": 61}, {"min_total": 65, "min_target": 60}) == "passed"`; total None → `"failed"`.
- [ ] **Step 2:** Run pytest → FAIL (import).
- [ ] **Step 3:** Implement. The window sizes are `int(s["pip_low_months"])` and `int(s["pip_target_months"])`.
- [ ] **Step 4:** Run pytest → all pass (previous 20 + new).
- [ ] **Step 5:** Commit `services/scorecard_math.py tests/test_scorecard_math.py` — "feat(scorecard): PIP trigger and result rules".

### Task 2: PIP lifecycle for managers (backend)

**Files:** Modify `models/rep_scorecard.py`. Create `services/rep_pip.py`. Modify `services/rep_scorecard.py` (`close_month` calls `rep_pip.check_triggers` at its end, also when it wrote 0 rows) and `routers/rep_scorecard.py`. Test: `$S/scorecard_test.py` section `t11`.

**Interfaces:**
- Consumes: Task 1 `pip_trigger`, `pip_result`. `rep_scorecard.closed_rows`, `compute_month`, `company_settings`, `month_key`, `now_utc`; `routers.coaching_insights._viewer`; and in `routers/rep_scorecard.py`: `_editor`, `_in_team`.
- Produces:
  - **Models:**
    - `RepPips`: id, representative_id (index), status, trigger_json Text, goals_json Text, started_on String|None, ends_on String|None, manager_signed_at, manager_signed_by, rep_signed_at, result_note, closed_at, created_at.
    - `RepPipCheckpoints`: id, pip_id (index), week Integer, due_on String, note Text|None, numbers_json Text|None, checked_at, checked_by, rep_ack_at. Unique `(pip_id, week)`.
  - **`services/rep_pip.py`:**
    - `ensure_tables(db)`;
    - `check_triggers(db, year, month) -> int` (drafts created);
    - `pip_out(db, pip) -> dict` (with checkpoints, rep_name, and `suggestion` when status is active and today ≥ ends_on);
    - `default_goals(s) -> {"min_total": s["pip_low_total"], "min_target": s["pip_target_pct"], "notes": []}`.
  - **Routes** (`/api/v1/rep-scorecard`):
    - `GET /pips?status=` (team; newest first);
    - `GET /pips/{id}` (team, else 404);
    - `PUT /pips/{id}` `{min_total?, min_target?, notes?: list[str] (≤3, each ≤300)}` (editor, draft only, else 409 «الخطة مو مسودة»);
    - `POST /pips/{id}/activate` (editor, draft only). It sets `started_on` = today (Baghdad), `ends_on` = started_on + `pip_days`, and manager_signed_at/by. It creates checkpoints for weeks 1..n, `due_on` = started_on + 7·week, while due_on ≤ ends_on. It sends a `pip` bell to the rep;
    - `PUT /pips/{id}/checkpoints/{week}` `{note}` (editor, active only). It stores the note and freezes `{"total", "status", "target"}` from `compute_month` for today, and sends a `pip` bell to the rep;
    - `POST /pips/{id}/cancel` `{note}` (editor, draft or active);
    - `POST /pips/{id}/close` `{result: "passed"|"failed", note}` (editor, active only, and today ≥ ends_on, else 422 «الخطة بعدها ما خلصت»).
  - Trigger numbers per closed month: `total` = row.total, `target` = card `subs.target.raw`.

- [ ] **Step 1: Tests `t11`**, on a fresh harness. Insert `rep_scorecards` rows straight into sqlite: rep 2 `2026-04` and `2026-05` with status red, total 50, card_json carrying `subs.target.raw` 40; rep 3 with the same months `insufficient`. Then:
  - `POST /close?month=2026-05` → exactly one draft, for rep 2, `trigger.rule == "low_total"`, months `["2026-05", "2026-04"]`, goals `{min_total: 65, min_target: 60}`.
  - Close again → still one PIP.
  - The `order_events` table has a `pip_draft` row for local_mgr's user and one for the admin user.
  - mgr `PUT` goals `{min_total: 70, notes: ["يزور صيدليات A كل أسبوع"]}` → 200.
  - Activate → `status == "active"`, `ends_on == started_on + 60 days`, 8 checkpoints, a `pip` event for local_ra.
  - Activate again → 409.
  - `PUT` goals now → 409.
  - Checkpoint 1 note → `numbers` has total/status.
  - Close → 422.
  - Set `ends_on` to yesterday in sqlite, then close `{result: "failed", note: "x"}` → status `failed`.
  - `no_manager_rep`: rep 3 has no manager in the harness. Update rep 3's 2026-04/05 rows to red with total 50, then `POST /close?month=2026-05` → a draft for rep 3, whose `pip_draft` events go only to admin users (none to local_mgr).
  - mgr `GET /pips/{rep-3 pip id}` → 404.
- [ ] **Step 2:** `bash $S/sc_fresh.sh t11` → FAIL (404).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `bash $S/sc_fresh.sh t2 t3 t4 t5 t6 t7 t8 t9 t11` → ALL PASS, and `bash $S/sc_fresh.sh t10` → ALL PASS.
- [ ] **Step 5:** Commit — "feat(scorecard): PIP lifecycle — drafts from closed months, activation, checkpoints, closing".

### Task 3: The rep's side (backend)

**Files:** Modify `services/rep_pip.py`, `routers/rep_scorecard.py`. Test: section `t12`.

**Interfaces — Produces:**
- `GET /my-pips`: any signed-in user. Returns his rep's PIPs that are not drafts, newest first, as `pip_out` without `suggestion`.
- `POST /my-pips/{id}/sign`: active only. Sets `rep_signed_at` (idempotent).
- `POST /my-pips/{id}/checkpoints/{week}/ack`: only a checkpoint with a note. Sets `rep_ack_at`.
- Another rep's id, or a draft → 404.

- [ ] **Step 1: Tests `t12`** (after making and activating a PIP for rep 2, as in t11):
  - repa `GET /my-pips` → one active PIP;
  - repb → `[]`;
  - repa sign → `rep_signed_at` set;
  - repb sign on it → 404;
  - repa ack week 1 after mgr wrote a note → `rep_ack_at` set;
  - ack week 2 (no note) → 409;
  - a draft PIP of rep 2 is not listed.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `bash $S/sc_fresh.sh t11 t12` → ALL PASS.
- [ ] **Step 5:** Commit — "feat(scorecard): the rep signs his PIP and acknowledges checkpoints".

### Task 4: Termination justification report (backend)

**Files:** Modify `services/rep_pip.py`, `routers/rep_scorecard.py`. Test: section `t13`.

**Interfaces — Produces:** `GET /pips/{id}/report` (admin, or a manager with the rep in his team; status `failed` else 409). It returns:

```
{"rep": {id, name, manager_name, areas: [names]}, "pip": pip_out,
 "generated_at": iso,
 "sections": {
   "target":    [{month, target, total, status}],                       # every closed month of the rep, oldest first
   "field":     {"months": [{month, reach, adherence, status}], "flagged": [{month, status}]},  # yellow/red months
   "coaching":  {"sessions": [{date, overall_pct, development_area, prev_plan_compliance}],
                 "trainings": [{topic, status, created_at}], "effect": coaching_effect|None},
   "integrity": {"gps": [{month, gps, misses: [...]}], "samples": "لا توجد بيانات بالنظام", "bonus_promises": "لا توجد بيانات بالنظام"},
   "credit":    {"appointments": [{month, due, kept}], "alerts": [{kind, reading, first_seen, status}]}},   # smart_alerts rep_id == rep, kinds buying_not_paying|postponing
 "settings_log": [...RepScorecardSettingLog rows for that rep...],
 "disclaimer": "هذا التقرير يعرض بيانات النظام فقط؛ قرار الإيقاف للإدارة"}
```

The monthly numbers come from the frozen cards (`subs.*.raw`, `inputs.*`), never recomputed.

- [ ] **Step 1: Tests `t13`:**
  - the failed PIP from t11 → 200, `sections.target` has 2026-04 and 2026-05, `disclaimer` exact, samples text exact;
  - an active PIP → 409;
  - mgr on rep 3's report → 404;
  - repa → 403.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `bash $S/sc_fresh.sh t11 t12 t13` → ALL PASS.
- [ ] **Step 5:** Commit — "feat(scorecard): termination justification report from frozen evidence".

### Task 5: Frontend — «خطط الإنقاذ» tab + bell

**Files:** Create `src/components/scorecard/PipTab.tsx`. Modify `src/api/scorecardApi.ts` (types `Pip`, `PipCheckpoint`, `PipReport`, plus calls for every route of Tasks 2–4), `src/pages/RepEvaluationPage.tsx` (5th tab `pip` «خطط الإنقاذ», after «مستشار المدير»; the tab bar may wrap to two rows on phones, with no horizontal scroll), and `src/components/NotificationBell.tsx`: kind `pip_draft` → `/rep-evaluation`, kind `pip` → `/my-pip`, plus the text «اضغط لفتح خطة الإنقاذ».

**Behaviour:**
- The list has a status filter and shows each PIP: rep, status chip, trigger text (e.g. «شهرين تحت 65: 2026-05 (50)، 2026-04 (50)»), dates, and both signatures.
- A **draft** can edit min_total, min_target and up to 3 notes, then «فعّل الخطة» (confirmed in a small in-page dialog).
- An **active** PIP shows checkpoints (week, due date, note box «سجّل الملاحظة», frozen numbers, «اطّلع المندوب ✓» when acked), «ألغِ», and «أغلق الخطة» once ended, showing the `suggestion`.
- A **failed** PIP has «تقرير الإيقاف» → `/rep-evaluation/pip/{id}/report`.
- Edit buttons only when `role === 'admin' || canEdit('rep_evaluation')`.

- [ ] **Step 1:** Implement.
- [ ] **Step 2:** `bash $S/fe_tsc.sh` → `other than DoctorVisitsPage: 0`.
- [ ] **Step 3:** Commit (frontend repo) — "feat(scorecard): PIP tab for managers".

### Task 6: Frontend — the rep's page, dashboard card, printable report

**Files:**
- Create `src/pages/MyPipPage.tsx`: route `/my-pip`, no `PermissionRoute`, any signed-in user, inside `Layout`.
- Create `src/components/scorecard/MyPipCard.tsx`: on `pages/Index.tsx` for reps only, renders nothing without an active PIP.
- Create `src/pages/PipReportPage.tsx`: route `/rep-evaluation/pip/:id/report` inside `PermissionRoute pageId="rep_evaluation"`.
- Modify `src/App.tsx` (lazy routes like the others), `src/pages/Index.tsx`.

**Behaviour:**
- **MyPipPage:** goals, dates, days left, checkpoints with the manager's notes, «أوقّع بالاطلاع» (once), and «اطّلعت ✓» per noted checkpoint. With no PIP it shows «ما عندك خطة إنقاذ».
- **PipReportPage:** A4-friendly. The header holds the rep, areas, manager, PIP dates and both signatures. The five sections are tables, in order:
  1. «ضعف تحقيق التاركت»
  2. «عدم الالتزام الميداني»
  3. «عدم التجاوب مع التدريب»
  4. «النزاهة»
  5. «الضرر الائتماني»
  
  Then «تغييرات الإعدادات», then the disclaimer as the last line. A «طباعة» button calls `window.print()`, and a print CSS hides the app chrome (`@media print`).

- [ ] **Step 1:** Implement.
- [ ] **Step 2:** Run `fe_tsc.sh`. Then the browser check on the local frontend (preview `alpha-group-frontend-local`, port 5174) against a harness seeded by `sc_fresh.sh t11 t12`:
  - as admin, the tab lists the PIPs and the report page renders all five sections;
  - as repa, `/my-pip` shows the active PIP and signing works.
- [ ] **Step 3:** Commit (frontend repo) — "feat(scorecard): rep PIP page, dashboard card, printable termination report".
