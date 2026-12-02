# Rep Scorecard, Manager Advisor & PIP — design

Date: 2026-12-02. Agreed with the owner in conversation (Arabic), from his pasted brief "Representative
Performance & Evaluation Module". "Your call" marks decisions the designer made that the owner can
still change.

## Why

Judge every sales rep **fairly and on evidence**, not on impression:
- one monthly score out of 100 that a manager can trust;
- the reason behind a weak score (skill, will, credit habits, or territory handling) with a concrete
  step for the manager;
- when a rep stays weak, a documented 60-day rescue plan (PIP). If that fails, an objective report
  of the system's timestamped evidence that justifies stopping the rep.

## What already exists (kept, extended, never broken)

- **Double Visit**: QR + GPS proximity (50 m), signed days, manager role
  observer/partial/model (= Observation / Shared Call / Demonstration), criteria
  prep/shelf/negotiation/collection/closing + route time, development points, training follow-up.
- **Rep evaluation page** (`rep_evaluation`, never shown to reps): target vs the calendar against
  peers, early indicators, coaching net effect with first (30 d) / final (60 d) warnings, external
  excuse backed by data. Supervisors tab with a weighted score 25/20/35/20.
- **Cycle Plan**: tier A/B/C (90-day sales rank) with frequency 3/2/1 a month, daily plan adherence.
- **Smart Report**: coverage, visits without result, collection appointments kept, returns vs company.
- **Rep targets** per month, overall (`product_id` NULL) and per product.
- **Customer locations** (`customer_locations`) and GPS on every visit log.
- Sale rule: an order is a sale when printed, dated by `printed_at` (Baghdad), minus approved returns.

## Owner decisions

1. Weights **50 / 25 / 15 / 10**: Commercial, Field, Double Visit, Integrity. The 4th pillar is GPS
   accuracy + shelf counts + returns, because the app has no samples or competitor data.
2. **Territory difficulty** per area: Mature 1.0, Developing 1.2, Emerging 1.5, set by the manager.
3. Status: **Green ≥ 80**, **Yellow 65–79**, **Red < 65**. A PIP is triggered by **< 65 for two
   closed months in a row**, or **target attainment < 60 % for three closed months in a row**.
   PIP lasts **60 days**.
4. **Collection gate**: when collection appointments kept are **< 75 %**, the sales score is capped
   at **70**, however high the sales.
5. **One warning system**: the scorecard is the warning. The existing coaching-effect warning
   becomes evidence inside it ("resistance to coaching").
6. Add three Double Visit criteria: **opening, scientific/product knowledge, objection handling**.
   Old sessions keep their criteria.
7. Approach A: extend the existing «تقييم المندوبين» page with tabs; scores of closed months are
   frozen as snapshots.

## Goals / non-goals / anti-goals

**Goals**: the three phases below, each shippable on its own after the owner's approval.

**Non-goals (now)**
- Medical (scientific) reps: shown as «غير مشمول حالياً» (your call). Their pillar 1 needs a
  different measure (doctor → pharmacy pull). Prod has no scientific reps today.
- Samples inventory, competitor tracking, unauthorized bonus promises: there is no data. The
  termination report says «لا توجد بيانات» for them rather than inventing a signal.
- A "critical breach" that turns a rep Red at once: not defined by the owner. Left for later.

**Anti-goals**
- A score built on too little data. Thin data must say so, never trigger a PIP.
- Numbers that change after the fact. A closed month is frozen. Evidence in a termination report
  must be exactly what the system showed at the time.
- The report deciding for the owner. It is evidence. The decision stays human, and it says so.
- Showing a rep his peers' numbers.

## Approaches considered

- **A (chosen)**: extend the rep evaluation page, live current month + frozen monthly snapshots.
- B: a separate new page. Rejected: two warning systems side by side, against decision 5.
- C: live only, no snapshots. Rejected: past scores drift, which weakens PIP triggers and the
  termination evidence.

---

## Phase 1 — Monthly scorecard

### Scores (each sub-score 0–100)

**Pillar 1, Commercial (50)**
- Overall target attainment, 60 % of the pillar: net sales ÷ the month's overall target, capped at 100.
- Focus SKUs, 20 %: achieved ÷ target over the products that have a per-product target for the rep
  that month (amount; qty when no amount). No product targets → sub-score left out.
- Collection, 20 %: collection appointments kept % (the Smart Report `_appointments_kept`).
- Gate: appointments kept < 75 % → the **sales part** (overall + focus) is capped at 70.

**Pillar 2, Field (25)**
- Reach, 40 %: targeted accounts visited at least once ÷ targeted accounts. Targeted = **A and B**
  pharmacies in the rep's areas (your call; all pharmacies would cap reach far below 50 %, since a
  rep has ~1,100 accounts). Setting `reach_tiers`.
- Frequency, 30 %: Σ min(visits, required) ÷ Σ required over the targeted accounts. Required comes
  from the Cycle Plan (`freq_A` / `freq_B`).
- Plan adherence, 30 %: the Cycle Plan's `month_adherence`. No plan at all → 0, not left out (your
  call: a rep without a plan is not following one).

**Pillar 3, Double Visit (15)**
- Mean `overall_pct` of the rep's signed sessions in the month. None this month → the latest signed
  session within 60 days. None at all → pillar left out.

**Pillar 4, Integrity (10)**
- GPS match, 50 %: the share of pharmacy visits logged within **150 m** (setting) of the pharmacy's
  known location. A visit with no GPS counts as a miss. A pharmacy with no known location is
  left out.
- Shelf counts, 25 %: visits with a shelf count ÷ visits, full mark at **30 %** (setting).
- Returns, 25 %: rep returns rate ≤ company rate → 100; ≥ 2 × company → 0; linear between.

**Territory difficulty**: each area has a level (default Mature). A rep's multiplier = the average of
his areas' multipliers weighted by their targeted accounts. It multiplies **overall target
attainment, focus SKUs and reach** before the cap at 100.

**Missing data**: a sub-score with no data is left out and its weight is spread over the rest of its
pillar. A pillar with nothing is left out and its weight spread over the other pillars. When the
pillars present weigh **< 60** in all → status **«بيانات غير كافية»** (grey): no colour, never
counts toward a PIP (your call).

**Total** = weighted sum, rounded to 1 decimal. Status by decision 3.

### Snapshots
- New table `rep_scorecards`: representative_id, month (YYYY-MM), total, status, pillars JSON (every
  sub-score with its raw inputs, e.g. 42/120 accounts), multiplier, settings used, computed_at,
  closed_at.
- The current month is computed live (not stored). A month is **closed** on day **3** of the next
  month, Baghdad time (setting `close_after_days`, to let late printing and returns settle). The
  same in-app periodic loop as Smart Reports does it. A closed row is never recomputed.
- An admin can trigger closing of a past month that has no row yet (first deploy: close the months
  since the rep's first visit, up to 3 back).

### Settings: company-wide, with per-rep overrides (owner decision, 2026-12-02)
Every rep is scored on **his own effective settings** = the company settings, with his override for
each key that has one.

- **Company settings (admin only)**, table `rep_scorecard_settings` (key/value, like
  `report_settings`): every key below.
- **Per-rep overrides**, table `rep_scorecard_overrides` (representative_id, key, value, set_by,
  set_at): set by the admin, or by a manager with `can_edit` on `rep_evaluation` for reps in his scope
  (`get_customer_scope`). Only these keys can be overridden:
  - pillar weights (4) and sub-score weights inside each pillar;
  - shelf target % (30), GPS radius m (150), `reach_tiers` (A,B);
  - collection gate threshold (75) and cap (70).
- **Company-wide only, never per rep** (the same ruler for everyone, so no manager can shield or
  push a single rep): status thresholds (80 / 65), PIP triggers (2 months < 65; 3 months target
  < 60 %), PIP length (60 d), territory multipliers (1.0 / 1.2 / 1.5), `close_after_days`.
- Validation: pillar weights sum to 100, and the sub-weights of each pillar sum to 100. Otherwise
  the save is refused with the reason.
- **Change log**, table `rep_scorecard_setting_log`: who, rep (or «الكل»), key, old → new, when.
  Shown in the settings dialog. The termination report lists the changes that touched that rep.
- A change applies to the **open month only**. A closed snapshot keeps the effective settings it
  was computed with (stored in the row).
- UI: one settings dialog with a scope picker «كل المندوبين» / one rep. For a rep, each field shows
  the company value beside it, a changed field is highlighted, and «↺ رجّع للعام» deletes the
  override. Reps with any override carry a «إعدادات خاصة» badge in the scorecard list.
- Area difficulty stays per **area**. Targets and daily visits stay per rep where they already live.

### Territory difficulty
New table `area_difficulty` (area_id, level, set_by, set_at). Set from the scorecard tab by admin or
by a role with `can_edit` on `rep_evaluation`.

### Double Visit criteria
Add `criterion` options: `opening` «الافتتاح», `product_knowledge` «المعرفة العلمية بالمادة»,
`objections` «الرد على الاعتراضات». Also `strength` / `development` with the same keys. The options
seeding today adds a kind only when it is missing entirely. It must add missing **keys** too. Old
sessions keep their own criteria (scores are per-session lists already).

### Unified warning
- The dashboard `WarningsCard` and the page show the **scorecard status**: Red and Yellow reps of the
  latest closed month, plus the live month marked «الشهر الحالي (مؤقت)».
- The coaching-effect warning (first/final) is no longer shown as a warning. It is shown inside the
  rep's scorecard as «أثر التدريب», and phase 3 uses it as evidence.

### UI (tab «البطاقة الشهرية»)
- Month picker; one row per rep: total, status colour, the four pillars as bars, trend arrow vs the
  previous closed month.
- A drawer per rep: every sub-score with its raw numbers (e.g. «زار 42 من 120 صيدلية A/B»), the
  multiplier and its areas, the gate if applied, the missing-data note, last 6 months.
- Settings dialog (admin) and an area difficulty editor.

## Phase 2 — Manager advisor (Skill vs Will)

Rules on the live month (closed months for history). A rep may match several; the first in this
order is primary. Thresholds are settings.
1. **Credit risk**: target attainment ≥ 90 % and (appointments kept < 75 % or ≥ 30 % of his sales went
   to pharmacies with an open `buying_not_paying` alert) → «شدّد سقف الائتمان واربط الحافز بالتحصيل».
2. **Skill gap**: plan adherence ≥ 80 % and visits ≥ 80 % of his daily target × working days so far
   (`rep_daily_targets`), but attainment < 70 % of what the calendar expects by today, and
   (Double Visit closing/negotiation < 60 or visits without result ≥ 60 %) → «Double Visit بدور نموذج
   عملي على الإغلاق». Button: add to the manager's Coaching Plan (existing).
3. **Will / burnout**: mean total of the last 3 closed months ≥ 75, and this month's plan adherence
   dropped ≥ 20 points below his own 3-month mean → «جلسة فردية وتحدي قصير». Button: create a
   short campaign (existing Campaigns module).
4. **Territory mismanagement**: A-account reach < 60 % while C-account reach is higher → «فعّل
   Auto-Fill بالـ Cycle Plan وراجع الأسبوع».
No match → «لا توجد ملاحظة». The tab «مستشار المدير» lists reps with their primary case, the
numbers behind it and the button.

## Phase 3 — PIP and termination justification

### PIP
- Table `rep_pips`: representative_id, trigger (rule + months + numbers), started_on, ends_on
  (+60 d), goals JSON (default: total ≥ 65 and target attainment ≥ 60 % by the end; the manager may
  add up to 3 written goals), status draft / active / passed / failed / cancelled, manager_signed_at,
  rep_signed_at, outcome note.
- Table `rep_pip_checkpoints`: pip_id, week (1–9), due_on, manager note, live numbers frozen at the
  check, rep_ack_at.
- When a trigger fires on closing a month, a **draft** PIP is created and the responsible manager
  and admin get a bell notice. The manager reviews the goals and activates it (signing). Nothing
  starts by itself without a manager (your call).
- The rep sees **only his own PIP**: goals, checkpoints, the manager's notes, and «أوقّع بالاطلاع».
  He never sees scores of peers. It shows as a dashboard card for him and a bell notice. It is not
  gated by `rep_evaluation`.
- At `ends_on`, the goals are checked against the live numbers: passed or failed (the manager
  confirms, with a note). One draft or active PIP per rep at a time: a trigger while one is open
  only adds the new month to its trigger record.

### Termination justification report
Available only for a **failed** PIP, to admin and the responsible manager. A print-ready page
(`window.print`, A4, RTL) with:
- the header: the rep, areas, manager, PIP dates, signatures and dates;
- the five evidence sections, each with the dated rows from the system:
  1. Target underperformance: monthly attainment from the snapshots.
  2. Field non-compliance: reach and plan adherence by month, and the dates the rep was in Yellow/Red.
  3. Resistance to coaching: signed Double Visits, development points with complied/not, score trend,
     trainings marked not complied, the coaching-effect result.
  4. Integrity: GPS misses with the date, pharmacy and distance. Samples / bonus promises →
     «لا توجد بيانات بالنظام».
  5. Credit damage: missed collection appointments, `buying_not_paying` and `postponing` alerts on
     his customers.
- The closing line: «هذا التقرير يعرض بيانات النظام فقط؛ قرار الإيقاف للإدارة».

## Permissions
- Page `rep_evaluation` (existing): view = all tabs; `can_edit` = area difficulty and PIP management.
- Settings and closing past months: admin only.
- The rep's own PIP: always visible to that rep only.
- No permission rows are enabled for roles. The owner does it (standing rule).

## Data reality (prod)
Only ~174 order lines are in the app, and there are 4 reps. Commercial scores will be thin, and
many months will show «بيانات غير كافية» until orders go through the app. This is by design.

## Left to the builder
Exact layout and component split, query batching (prod has ~19 areas per rep: one pass per month, no
per-area loops), index choices, and the tests for each sub-score with its edge cases (no target, no
plan, no locations, zero visits, a rep with no areas).
