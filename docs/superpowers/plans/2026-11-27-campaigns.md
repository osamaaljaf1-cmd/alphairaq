# Campaigns (Sales Gamification) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/campaigns` page where managers launch item / collection / quota campaigns with per-rep goals, and reps see their progress, the top three of their league, their team and their badges.

**Architecture:** FastAPI router `routers/campaigns.py` (prefix `/api/v1/campaigns`) over new tables in `models/campaigns.py`; all scoring in `services/campaigns.py`, computed on read from orders / payments / shelf counts / cycle day plans. React page `pages/CampaignsPage.tsx` (manager and rep modes), an order-screen package picker, bell notices.

**Tech Stack:** FastAPI + async SQLAlchemy (create_all: new tables only), React + TS + Tailwind (RTL), local harness `scratchpad/coaching_api_test.py`.

**Spec:** `docs/superpowers/specs/2026-11-27-campaigns-design.md`

## Global Constraints

- New tables only; never new columns on existing tables.
- Sale rule: an order counts when printed (`COUNTED_ORDER_STATUSES`, day of `coalesce(printed_at, created_at)` in Baghdad).
- Dates are Baghdad dates, windows inclusive of start and end.
- Permission page id `campaigns`; seeded with view for admin only (`_DEFAULT_VIEW_ROLES` untouched; admin gets view by the seed's admin rule).
- Manage (create / edit / goals / teams / leagues / approve / reject) = admin, or a role with `can_edit` on `campaigns`; a manager acts on his team only (`get_customer_scope` / assigned reps).
- Arabic UI copy in Iraqi dialect; buttons with `!w-auto` (global mobile CSS).
- Push only on the owner's word ("ثبت").

## Review Focus

1. A rep with no goal row (added after launch) — gets the suggested goal on read, never a divide-by-zero.
2. Cancelled payments and unprinted / rejected orders never count.
3. An order edited after the campaign (lines changed) — quota detection reads the current lines.
4. A provincial warehouse with one count only — shows "needs a count", contributes 0, does not crash.
5. A manager reading / editing a campaign rep outside his team — 403.

---

### Task 16: Models, leagues, teams, permission page

**Files:** Create `models/campaigns.py`; Modify `routers/migrate.py` (`_SEED_PAGES` += `"campaigns"`); Create `routers/campaigns.py`; Test: `scratchpad/coaching_api_test.py` (Task 16 block).

**Produces:** tables `campaigns(id, name, kind, league, start_date, end_date, prize, min_collection_pct, status, created_by, created_at, finalized_at)`, `campaign_products(campaign_id, product_id)`, `campaign_package_lines(campaign_id, product_id, min_qty, gift_qty, bonus_pct)`, `campaign_goals(campaign_id, representative_id, goal)`, `campaign_rejections(campaign_id, pharmacy_id, by, at)`, `campaign_results(campaign_id, payload JSON text, at)`, `rep_leagues(representative_id PK, league)`, `teams(id, name)`, `team_members(team_id, representative_id unique)`.
Endpoints: `GET /campaigns/setup` → `{reps:[{representative_id,name,league,team_id}], teams:[{id,name}], products:[{id,name}]}`; `PUT /campaigns/leagues/{rep_id} {league}`; `POST /campaigns/teams {name}`; `PUT /campaigns/teams/{id} {name, member_ids}`; `DELETE /campaigns/teams/{id}`.

- [ ] Test: mgr `GET setup` lists rep 2 with league `baghdad`; rep → 403 on PUT league; mgr sets rep 2 `province`; create team "الكرخ" with [2], setup shows `team_id`; adding rep 2 to a second team moves him; rep outside mgr team → 403.
- [ ] Run (fails), implement, run (passes), commit.

### Task 17: Campaign CRUD and goal suggestions

**Files:** Modify `routers/campaigns.py`; Create `services/campaigns.py`.

**Produces:** `suggest_goal(db, campaign, rep_id) -> float`; `POST /campaigns` `{name, kind, league, start_date, end_date, prize, min_collection_pct, product_ids?, package?: [{product_id,min_qty,gift_qty,bonus_pct}], goals?: {rep_id: goal}}`; `PUT /campaigns/{id}` same body; `PUT /campaigns/{id}/goals {rep_id: goal|null}`; `GET /campaigns/{id}/suggest` → `{rep_id: suggested}`; `DELETE /campaigns/{id}` (no results yet).
Validation (422): kind in item|collection|quota; end ≥ start; item needs products; quota needs ≥ 2 package lines with min_qty > 0.

- [ ] Test: item campaign with a rep target of 300 units/month over 10 days of a 30-day month suggests 100; without target uses 60-day average × days × 1.2; quota suggests weak target / min, else 5; invalid bodies 422; rep cannot create (403).
- [ ] Run, implement, run, commit.

### Task 18: Progress, gatekeeper, ranking, teams

**Files:** Modify `services/campaigns.py`, `routers/campaigns.py`.

**Produces:** `progress(db, campaign, reps) -> {rep_id: {value, goal, pct, extra}}`; `GET /campaigns` (list with my progress for a rep, counts for a manager); `GET /campaigns/{id}` → `{campaign, leagues: {baghdad: [...], province: [...]}, teams: [...], me?}` where each rep row = `{representative_id, name, value, goal, pct, locked, collect_pct}`; a rep receives only the top three of his league + his own row + team table.
Rules: item (Baghdad) units from printed orders; collection = sum `net_received` of non-cancelled payments by the rep's user; quota = orders meeting every package min (one per order) + weak units; gatekeeper collected/sold ≥ `min_collection_pct` (sold 0 → pass); team score = mean pct.

- [ ] Test: printed order of 40 units in window counts, unprinted and out-of-window do not; cancelled payment excluded; quota order with weak 100 + strong 20 = 1 package, weak 99 = 0; lock when collected 50% < 80%; rep sees top-three only (not other ranks); team mean.
- [ ] Run, implement, run, commit.

### Task 19: Provincial sell-out

**Files:** Modify `services/campaigns.py`.

**Produces:** `warehouse_sellout(db, rep, product_ids, start, end) -> {value, warehouses:[{pharmacy_id,name,out,needs_count}]}` used for item campaigns when the rep's league is `province`.
Rule: warehouses = pharmacies of the rep's areas typed `warehouse` (`customer_types` else name). Per warehouse/product: count A = latest count ≤ start (else first count in window), count B = latest count ≤ end and after A; out = A + deliveries (A, B] − B, floored at 0; no pair → `needs_count`.

- [ ] Test: counts 50 (day -1) and 20 (day 5) with 30 delivered between → 60 out; single count → needs_count, value 0.
- [ ] Run, implement, run, commit.

### Task 20: Side awards, rejections, results, notifications

**Files:** Modify `services/campaigns.py`, `routers/campaigns.py`.

**Produces:** in `GET /campaigns/{id}`: `awards: {improvement: {representative_id,name,growth_pct}|null, new_pharmacies: [{representative_id,name,count,pharmacies:[{id,name}]}]}`; `POST /campaigns/{id}/reject-pharmacy {pharmacy_id}`; `POST /campaigns/{id}/finalize` (after end date: freezes ranking + awards in `campaign_results`, status `final`); `GET /campaigns/notifications` (started ≤ 2 days ago, ends tomorrow, finalized ≤ 3 days ago — for reps of the league).

- [ ] Test: pharmacy with first printed order in window counts as new for that rep, rejected one does not; finalize before end → 409, after → stored and read back unchanged after new orders; notifications per rule.
- [ ] Run, implement, run, commit.

### Task 21: Badges

**Files:** Modify `services/campaigns.py`, `routers/campaigns.py`.

**Produces:** `GET /campaigns/badges?month=YYYY-MM&rep_id=` → `[{key: sniper|retention|coverage, earned: bool, detail}]`.
Rules: sniper = adherence ≥ 95% in two consecutive Sat–Thu weeks (from `cycle_day` adherence of the week's days); retention = ≥ 3 pharmacies AR at month start (`pharmacy_auto(db, month_start - 1 day)`) with ≥ 2 printed orders by the rep this month; coverage = every tier-A pharmacy of the rep's areas visited by him this month (no A accounts → not earned).

- [ ] Test: two weeks of fully kept plans → sniper; coverage with the A pharmacies visited.
- [ ] Run, implement, run, commit.

### Task 22: Frontend page (manager + rep), nav, permission

**Files:** Create `src/api/campaignsApi.ts`, `src/pages/CampaignsPage.tsx`, `src/components/campaigns/*`; Modify `src/App.tsx` (route `/campaigns`, `PermissionRoute pageId="campaigns"`), `src/utils/types.ts` (`PageId` += `'campaigns'`), `src/layouts/Layout.tsx` (nav item «الحملات»), Permissions page labels.

- [ ] Manager: list (running/ended), create form (kind, dates, league, prize, gatekeeper, products or package lines, goals table pre-filled from `/suggest`), campaign detail (per-league ranking, locks, awards, teams, finalize, reject pharmacy), teams & leagues tab. Rep: running campaigns with own bar, top three, team, badges.
- [ ] `npx tsc -p tsconfig.app.json --noEmit` clean except the 3 known DoctorVisitsPage errors; commit.

### Task 23: Orders package picker and bell

**Files:** Modify `src/pages/Orders.tsx`, `src/components/NotificationBell.tsx`.

- [ ] «باقة كوتا» lists packages of running quota campaigns (`GET /campaigns/packages`, backend endpoint added here with a test) and adds their lines (min qty, gift qty, bonus % of line value); bell reads `/campaigns/notifications`.
- [ ] Typecheck, browser check on the local harness (manager creates each kind, rep sees bar/top three, package fills cart, offline not required), commit.
