# Smart Reports Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Smart alerts on the dashboard and a Reports page that separates rep problems from
customer / market problems. It covers five signals, plain readings and suggestions, tasks that land
in the Cycle Plan day, and a live "don't give bonus" warning on the order screens.

**Architecture:**
- A periodic in-app job computes the signals into `smart_alerts`.
- `refresh_pharmacy_alerts` re-evaluates one pharmacy after a payment or a printed order.
- The order screens call a live per-pharmacy flags endpoint.
- The frontend has a dashboard card, a Reports page with two tabs, and a banner on the order screens.

**Tech Stack:** FastAPI with async SQLAlchemy (backend `alphairaq`); React, TypeScript, Tailwind
(frontend `atmos-export/app/frontend`).

**Spec:** `docs/superpowers/specs/2026-11-30-smart-reports-design.md`

## Global Constraints

- Sales count once printed (`COUNTED_ORDER_STATUSES`), dated `coalesce(printed_at, created_at)` in
  Baghdad time.
- New tables are created on first use (`__table__.create(checkfirst=True)`). New columns are never
  added to existing tables.
- Scope comes from `services/area_scope.get_customer_scope`. The page id is `reports`.
  - Do NOT enable it for any role; the owner does.
  - Register it in `routers/migrate._SEED_PAGES`, `routers/custom_roles._ALL_PAGES`, the frontend
    `PageId`, and `Permissions.PAGES`.
- Arabic UI in Iraqi wording, RTL, no horizontal page scroll on phones. Percentages are wrapped in
  `⁦…⁩`.
- Nothing is pushed until the owner says «ثبت». `tools/phenix_sync/*` is never committed.
- Typecheck: `npx tsc -p tsconfig.app.json --noEmit`. Only the 3 known DoctorVisitsPage errors are
  allowed.

## Review Focus

1. A pharmacy whose debts are saved under "name + area": the debt and payment signals must match
   names through `pharmacy_name_keys`.
2. Re-running the job must not duplicate alerts or reopen tasked ones. Closing must only touch alerts
   of the kinds and subjects actually evaluated.
3. A rep's alert list must never show customers outside his scope (alerts carry `area_id` and
   `rep_id`).
4. The live flags right after a payment: `buying_not_paying` must clear at once if the payments
   recover.
5. Small or empty data (no orders, an area with 0 pharmacies, a product with no buyers) must give no
   division errors and no alerts.

---

### Task 1: Store, settings and signals (backend)

**Files:**
- Create: `models/smart_alerts.py` (SmartAlerts, ReportSettings, ReportJobRuns)
- Create: `services/report_signals.py`, the five signals; each returns `list[dict]` alert drafts.
- Create: `services/report_engine.py`, with:
  - `settings(db)`;
  - `run_all(db, today)`;
  - `refresh_pharmacy_alerts(db, pharmacy_id)`;
  - `pharmacy_flags(db, pharmacy_id, today)`;
  - `ensure_tables(db)`.
- Test: `scratchpad/reports_test.py` (harness API)

**Interfaces:**
- Alert draft: `{key, kind, severity, subject_type, subject_id, product_id, area_id, rep_id, reading, suggestion, data, amount}`
- `async def run_all(db, today: date) -> dict`: returns counts. It upserts by key, and closes the open
  (not tasked) alerts of the evaluated kinds that are absent from this run.
- `async def pharmacy_flags(db, pharmacy_id, today) -> list[dict]`: live `buying_not_paying` and
  `postponing` for one pharmacy.

Steps:
- [ ] Write `reports_test.py` cases, one seeded scenario per signal, asserting the kind, severity and
  numbers in `data`:
  - reorder by cadence;
  - reorder from shelf;
  - other_source;
  - doctor_gap: from the report pharmacy, and from a link;
  - postponing;
  - buying_not_paying (the payment drop case, and the overdue invoice case);
  - area_gap;
  - area_growth.
- [ ] Implement models, settings defaults (the spec's table), and the signals.
- [ ] Implement `run_all` (upsert / close) and `pharmacy_flags`.
- [ ] Run the test, then commit.

### Task 2: Engine job, event hooks, router (backend)

**Files:**
- Modify: `main.py`: lifespan starts `report_engine.loop()`.
- Modify: `routers/debts.py`: after pay and after cancel, call `refresh_pharmacy_alerts`
  (best effort).
- Modify: `routers/orders.py`: after an update whose status is `printed`, the same call.
- Modify: `services/cycle_day.py`: add the `alert` reason, priority 2.
- Create: `routers/reports.py`, with prefix `/api/v1/reports`:
  - `GET /alerts?kind=&severity=&status=open&limit=`: scoped.
  - `GET /summary?month=`: the four pulse cards.
  - `GET /reps?month=`: per rep:
    - plan adherence;
    - coverage (visited / territory accounts);
    - target % and net sales;
    - collected;
    - appointments kept;
    - average Double Visit score;
    - badges;
    - for medical reps: doctor visits, % with a pharmacy, conversion.
  - `GET /area-products`: reach matrix.
  - `GET /pharmacy/{id}/flags`
  - `POST /alerts/{id}/task {rep_id, date}`
  - `POST /refresh` (admin)
  - `GET /settings`, `PUT /settings`
- Modify: `routers/migrate.py`, `routers/custom_roles.py`: page id `reports`.

Steps:
- [ ] Extend `reports_test.py`:
  - the job is idempotent (run twice → same ids);
  - payment → the flag clears;
  - task → a `Cycle_day_items` row with reason `alert`, and the alert becomes `tasked`;
  - a rep's scope;
  - a 403 without the permission.
- [ ] Implement, run, commit.

### Task 3: Frontend

**Files:**
- Create: `src/api/reportsApi.ts`.
- Create: `src/components/reports/SmartAlertsCard.tsx`, the dashboard card with the top 5.
- Create: `src/components/reports/AlertRow.tsx`, a shared row: reading, suggestion, details, and
  turning it into a task.
- Create: `src/components/reports/TaskDialog.tsx`.
- Create: `src/components/reports/PharmacyFlagsBanner.tsx`.
- Create: `src/pages/ReportsPage.tsx`, with:
  - the pulse;
  - tab «المندوبين»;
  - tab «الزبائن والمناطق والمواد»: the rescue / gaps / financial lists and the area × product table;
  - the settings dialog.
- Modify: `App.tsx` (route `/reports`), `layouts/Layout.tsx` (menu), `utils/types.ts` (PageId),
  `pages/Permissions.tsx` (PAGES).
- Modify: `pages/Index.tsx`: the card, when allowed.
- Modify: `pages/Orders.tsx`: the banner in the create dialog after a pharmacy is chosen, and in the
  view dialog.
- Modify: `api/cycleApi.ts` and `components/cycle/DailyPlan.tsx`: the `alert` reason label «تنبيه»
  and its colour.

Steps:
- [ ] Implement.
- [ ] `tsc` and eslint.
- [ ] Browser check as a manager and as a rep: card, page, task into the plan, order banner.
- [ ] Commit.

### Task 4: Final checks

- [ ] Full harness suite (`run_coaching_api.sh 99`) on a fresh DB, plus `reports_test.py`.
- [ ] Re-read the spec against the result. Report deviations as rulings.
