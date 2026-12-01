# Smart Reports (Customer & Rep Intelligence) — design

Date: 2026-11-30. Agreed with the owner in conversation (Arabic). "Your call" marks decisions the
designer made that the owner can still change.

## Why

Managers should see **where the system is weak** and decide, without hunting through pages. The page
must also tell a **rep problem** (needs coaching, a route change, accountability) apart from a
**customer / market problem** (needs a promotion, an availability fix, a credit decision).

It links reps, customers, products and areas:
- a rep with his customers;
- an area with each product and each customer;
- the medical (scientific) rep with his doctors, the product presented, the pharmacy's pull and the
  doctor's response over a set period.

The program should read the data itself, write a plain sentence about it and suggest a step. A
manager can turn the suggestion into a task in the rep's daily plan.

## Goals / non-goals / anti-goals

**Goals (phase 1)**
- A short list of smart alerts on the dashboard, with the details on a new Reports page.
- Five signals (below), each with a plain-language reading and a suggested action.
- Alerts become tasks that land in the rep's Cycle Plan day and close by themselves.
- The "buys but doesn't pay" warning appears on the order screens at the moment of decision.
- A rep tab and a customers / areas / products tab.

**Non-goals (later)**
- Market share per governorate from the owner's market sales data. This is **phase 2**; this design
  only keeps room for it (see "Phase 2 hook").
- Route efficiency, next best action, the neighbourhood halo, a 0-100 churn score, and AI-written
  text. The readings are rule-based; Claude could later rephrase them.
- Share of a pharmacy's wallet: we have no data on its purchases from other companies.

**Anti-goals: it fails, even if it works, when**
- alerts flood the managers, so they stop reading them;
- an alert cannot be checked: every alert must carry the numbers it was made from;
- a customer / market problem is charged to the rep, or a rep problem is hidden behind "the market";
- the order screen warning uses a stale number (a pharmacy that paid an hour ago is still flagged).

## Decisions (owner)

- **Shape:** alerts first (dashboard), details on the Reports page; readings, suggestions, and tasks.
- **Tasks:** they go into the rep's **Cycle Plan daily plan** as a required call (option A). They
  close by themselves and count in plan adherence.
- **Doctor–pharmacy gap:** watch the **pharmacy written in the doctor visit report**, not every
  pharmacy of the doctor's area.
  - Your call (the owner said «نفذ» without picking): also watch the pharmacies linked to the doctor
    in `doctor_pharmacy_links`, which the medical rep or the manager set.
  - The alert says whether the pharmacy came from the report or from the link.
- **Engine:** approach 3 (below). Periodic computation feeds the dashboard, the reports and the tasks.
  The order-screen warnings are computed live for that one pharmacy, and a payment or an order closes
  the alerts it answers right away.
- **Signal rules:** as listed under "Signals", with the owner's wording for the warnings.
- **"Don't give bonus" warning:** shown on the order screens. The rep sees it when picking the
  pharmacy for a new order; the manager and accounting see it when approving.

## Approaches considered

1. **Compute everything when the page opens.** Simple and always fresh, but heavy on every dashboard
   load. Alerts have no stable identity, so tasks cannot link to them and there is no history.
2. **A periodic job that stores the alerts.** Fast pages, stable alert ids, history and trends. But a
   number can be hours old, and the server has no periodic job today.
3. **Both (chosen).** The periodic job stores the alerts. The order-screen checks run live for one
   pharmacy, and a payment or a printed order re-evaluates that pharmacy's alerts at once. This gives
   a fast dashboard and stable tasks, and the bonus decision never rests on an old number.

## Signals (phase 1)

Every signal produces alerts with:
- `kind` and a subject: pharmacy, doctor, or area, plus a product where it applies;
- a severity (critical / warning / positive);
- a reading: one Arabic sentence with the numbers;
- a suggestion;
- `data`: the numbers behind it.

Sales follow the app's rule: an order counts once printed (`COUNTED_ORDER_STATUSES`), dated by
`printed_at` in Baghdad time. The thresholds live in settings (see "Settings") with the defaults
below.

### 1. Order rhythm broken (`reorder`, `other_source`)

**With shelf counts** for the pharmacy, reuse `services/shelf_consumption.consumption`:
- **`reorder` (warning):** a product whose `need_by` has come (stock runs out within `lead_days` = 3)
  and no order is on its way.
  - Reading: «صيدلية X: مادة Y تخلص بحدود {date} (يصرف {rate}/يوم، باقي {stock})».
  - Suggestion: «زيارة لأخذ طلبية قبل {need_by}».
- **`other_source` (critical):** the shelf grew more than our deliveries explain, so the pharmacy
  bought elsewhere.
  - Reading: «صيدلية X اشترت مادة Y من مصدر ثاني».
  - Suggestion: «تأكد من السعر والتوفر عدنا».

**Without shelf counts**, per pharmacy **and per product** (owner rule):
- Applies to a product ordered at least `reorder_min_orders` (3) times in `reorder_history_days`
  (180).
- Usual interval = the average gap between its order days.
- If more than `reorder_slack` (1.5) × the interval has passed since the last order → `reorder`.
- Reading: «صيدلية X جانت تطلب مادة Y كل {n} يوم، صارلها {m} يوم».

The Cycle Plan keeps its own `reorder_due` (per pharmacy, 1.2×) for choosing calls. Your call: the
alerts follow the owner's per-product rule. Both read the same shelf data.

### 2. Doctor → pharmacy gap (`doctor_gap`)

Source: doctor visit reports (`activity_logs.type = doctor_visit`) that record `item_id` and
`pharmacy_id`.

- **Rule:** the doctor got ≥ `gap_visits` (2) visits presenting product P within `gap_window_days`
  (60), and the written pharmacy had no counted order containing P from the first of those visits
  until `gap_wait_days` (30) after it.
  - A `deal` visit counts `gap_deal_weight` (2).
  - The alert can only be raised once those 30 days have passed.
- **Severity:** critical if any of those visits was a deal, otherwise warning.
- **Reading:** «د. X انزار {n} مرات على مادة P (آخرها {date})، وصيدلية Y ما سحبت P خلال 30 يوم».
- **Suggestion:** «تأكد من توفر P بصيدلية Y وسعرها».
- **Owner:** the scientific rep who logged the visits. The alert also shows the sales rep of the
  pharmacy.
- A doctor visit without a pharmacy raises nothing. Instead, the rep tab shows the share of each
  scientific rep's reports that name a pharmacy.

### 3. Collection postponing (`postponing`)

- A **postponement** is a debt follow-up visit logged after the previous follow-up's appointment
  date(s) had passed with no payment from the customer in between.
- Count the consecutive postponements since the customer's last payment, using the chain in
  `routers/collections._resolve_appointments`.
- If ≥ `postpone_count` (2), meaning the third appointment without a payment → critical alert.
  - Reading: «صيدلية X أجّلت موعد السداد {n} مرات ورا بعض ({dates})».
  - Warning text (owner): «يوجد خطر عدم الالتزام بالسداد».

**Payment reliability (shown on the customer tab, no alert)**, over the last 90 days:
- the share of the customer's appointments that a payment met by their date;
- the average days from invoice date to paid off.

### 4. Buying without paying (`buying_not_paying`)

- **Window:** the last `bnp_window_days` (60) against the 60 before.
- **Rule:** counted order value now ≥ the value before (it keeps buying), AND either
  - payments now < `bnp_pay_drop` (0.5) × payments before, or
  - an invoice older than the credit period (`credit_days`) is still open.
- **Severity:** critical.
- **Warning text (owner):** «الزبون يشتري ولا يسدد — يرجى عدم إعطاء بونص لحين التسديد».
- **Reading:** the two windows' order value and payments, and the overdue amount.

### 5. Product in an area (`area_gap`, `area_growth`)

Computed per area (the leaf area a pharmacy belongs to; your call) and per product, over
`area_window_days` (90).

- **Reach:**
  - Numerator: pharmacies of the area that bought the product (a counted order containing it).
  - Denominator: pharmacies of the area.
  - Only customers of type pharmacy count; warehouses and points of sale are left out (your call).
- **Average of the other areas:** buyers in all other areas / pharmacies in all other areas.
- **`area_gap` (warning, "فرص ضائعة"):** fires when reach < `area_gap_ratio` (0.6) × the other
  areas' average.
  - Only for areas with ≥ `area_min_pharmacies` (5) pharmacies.
  - Only for products whose company-wide reach is ≥ 10% (your call: no noise from niche items).
  - Reading: «مادة P توصل لـ{a}% من صيدليات {area}، ومعدل باقي المناطق {b}% — يوجد فرص ضائعة ({missing} صيدلية ما تشتريها)».
  - Suggestion: «عرض/حملة لمادة P بمنطقة {area}», with the list of non-buying pharmacies.
- **`area_growth` (positive, "تطور بالمنطقة"):** the product's net sales in the area rose
  ≥ `area_growth_pct` (20%) against the 90 days before.

The Reports page can roll areas up to their governorate (the area tree already has governorate
nodes).

## Where it shows

### Dashboard (`/`)

A «تنبيهات ذكية» card shows the top 5 open alerts in the viewer's scope:
- order: critical before warning before positive, then by amount at stake;
- each one: icon, reading, suggestion, «التفاصيل» (→ `/reports?alert=<id>`), and «حوّلها لمهمة»
  (only for those allowed);
- «عرض الكل» goes to the Reports page.

### Reports page (`/reports`, new page id `reports`)

**Top strip, four cards for the period** (this month by default):
- plan adherence;
- net sales vs target;
- collected;
- open critical alerts.

**Tab «المندوبين»**, one row per rep:
- plan adherence (`cycle_day.month_adherence`);
- coverage of A / B / C (`cycle_plan._coverage`);
- net sales vs target (the Target page's numbers);
- collected;
- collection appointments kept (`collections._visits_on_due_dates`);
- Double Visit score (the coaching / rep evaluation numbers);
- automatic badges, by rules (your call):
  - «تغطية عالية بس سحب زبائنه نازل»: coverage ≥ 80% and his customers' sales −20% vs the previous
    period;
  - «زيارات كثيرة بأثر بيعي قليل»: visits above the team median and sales vs target below 60%;
  - «تحصيل متأخر»: appointments kept < 50% or overdue debts rising.
- For scientific reps:
  - doctor visits;
  - the share of reports naming a pharmacy;
  - the share of item visits followed by the pharmacy's pull within 30 days (1 − gap rate).

Rep alerts and customer alerts stay separate. A customer alert never lowers a rep's numbers; it only
appears in his customers' list.

**Tab «الزبائن والمناطق والمواد»**:
- **Rescue list:** `reorder`, `other_source`, and AR customers.
- **Doctor–pharmacy gaps:** `doctor_gap`.
- **Financial risk:** `postponing` and `buying_not_paying`, with each pharmacy's payment reliability.
- **Area × product table:**
  - each cell shows the reach % and is coloured against the other areas' average;
  - opportunities and growth are marked;
  - pick an area → its products; pick a product → its non-buying pharmacies.

Every alert row opens its numbers and the customer's history (the pharmacy history built this week,
`/customer-activity/pharmacy/{id}`).

### Order screens

On choosing the pharmacy in a new order (`Orders.tsx`, create dialog), and on the order's details and
approval for the manager and accounting:
- call `GET /api/v1/reports/pharmacy/{id}/flags`. It computes signals 3 and 4 live for that one
  pharmacy.
- If the call is flagged, show a red banner with the owner's text.
- Warn only, never block (your call).

## Alerts store and engine

### Tables (new; created with `create_all` or on first use)

`smart_alerts`:

| Column | Meaning |
|---|---|
| id | |
| key | unique: kind + subject + product, so one alert per situation |
| kind | the signal |
| severity | critical / warning / positive |
| subject_type | pharmacy / doctor / area |
| subject_id | |
| product_id | nullable |
| area_id | |
| rep_id | the owning rep, for scope |
| reading | the Arabic sentence |
| suggestion | the suggested step |
| data | JSON: the numbers behind it |
| amount | the amount at stake, for sorting |
| status | open / tasked / closed |
| first_seen, last_seen | |
| closed_at, closed_reason | |
| task_item_id | the plan item it became |

`report_settings`: key / value, like `Cycle_settings`.

`report_job_runs`: one row per run (started, finished, counts, error). It doubles as a lock so that
two replicas don't run at once.

### The job

- An in-app asyncio loop starts in `main.py`'s lifespan and runs every `job_hours` (4).
- Before running, it takes the lock: a run started under 30 minutes ago and not finished, or one that
  finished within `job_hours`, means skip.
- An admin «تحديث الآن» button triggers a run.
- Each run:
  1. Computes every signal.
  2. Upserts by `key`, refreshing `last_seen`, the reading and the data.
  3. Closes the open alerts whose situation no longer holds (`closed_reason = "resolved"`).

  It is idempotent.

### Close on event

`refresh_pharmacy_alerts(db, pharmacy_id)` re-evaluates the pharmacy signals (1, 3, 4, and 2 for its
products) for one pharmacy. It runs after a payment is saved or canceled, and after an order is
printed. It is best effort: an error is logged and never fails the payment or the order.

### Tasks → Cycle Plan

«حوّلها لمهمة» takes a rep (default: the alert's rep) and a date (default: the next working day).

**What it creates:** a `Cycle_day_items` row:
- `reason = "alert"`: a new reason, priority 2, added to `REASONS` / `PRIORITY`;
- `note` = the reading;
- `need_by` / `amount` where they apply.

The alert becomes `tasked` with `task_item_id`.

**Planned or not:**
- Added before that day started → a planned call, counted in adherence.
- Added on the day after it started → unplanned, as the existing rule says (your call: keep that rule
  rather than special-case alerts).

**Done:** the existing `item_state` decides: a visit to the customer that day, or a payment for
collection-type alerts (`postponing`, `buying_not_paying`; your call).

**When the date passes:**
- If the cause still holds, the alert goes back to `open` with «المهمة ما انعملت ({date})» added to
  its data.
- If the cause cleared, the alert closes as `resolved`.

**Doctor alerts** (`doctor_gap`) can be tasked to the scientific rep (the doctor) or to the sales rep
(the pharmacy). Default: the pharmacy's sales rep, because the fix is availability at the pharmacy
(your call).

## Permissions and scope

New page id `reports` (Permissions page). The owner enables it per role; the builder does not.
- **View:** the dashboard card and the Reports page.
- **Add:** «حوّلها لمهمة» and «تحديث الآن» (admin only for the latter).

**Scope:** `services/area_scope.get_customer_scope`. A rep sees alerts on his customers, a supervisor
his reps' customers, a manager or admin everything.

**`/reports/pharmacy/{id}/flags`:** allowed to `orders`, `pharmacy_visits` or `reports` viewers who
can see that pharmacy.

## Settings (admin, on the Reports page; defaults)

| Key | Default |
|---|---|
| `job_hours` | 4 |
| `reorder_min_orders` | 3 |
| `reorder_history_days` | 180 |
| `reorder_slack` | 1.5 |
| `lead_days` | 3 |
| `gap_visits` | 2 |
| `gap_window_days` | 60 |
| `gap_wait_days` | 30 |
| `gap_deal_weight` | 2 |
| `postpone_count` | 2 |
| `bnp_window_days` | 60 |
| `bnp_pay_drop` | 0.5 |
| `area_window_days` | 90 |
| `area_gap_ratio` | 0.6 |
| `area_min_pharmacies` | 5 |
| `area_growth_pct` | 20 |

## Phase 2 hook: market share

The owner has company sales per governorate.

**Later:**
- a `market_sales` table (governorate area id, product or molecule, company, period, units, value);
- a product mapping between their names and ours;
- share = our net sales in the governorate / the market;
- signals such as «حصة مادة P بمحافظة X نازلة».

**Now:** keep signal 5 keyed by area id, so that it rolls up to the governorate, and keep product ids
on every alert.

## Testing

Use the local harness (`scratchpad/restart_coaching.sh`, fresh DB) with one API test per signal:
seed orders, shelf counts, doctor visits, appointments and payments, then assert the alert, its
reading numbers and its closing.

Also test:
- the job is idempotent and holds its lock;
- the live flags change right after a payment;
- a task lands in the plan, counts, and closes or reopens;
- scope (a rep sees only his own).

Typecheck with `npx tsc -p tsconfig.app.json --noEmit`, then a browser check as a rep and as a
manager. Nothing is pushed until the owner says «ثبت».

## Left to the builder

- Exact Arabic wording of the readings and suggestions: keep the numbers, short, Iraqi tone like the
  app.
- Query shapes and batching.
- Card and table styling: the app's existing look, RTL, no horizontal scroll on phones.

---

## Addendum, 2026-12-01: additions after the demo

The owner looked at a demo with 6 months of local data. Order-rhythm alerts flooded (43 of 57), so
they asked for the fixes and the ideas below.

**Production facts (read-only):**
- All 4,888 pharmacies have `credit_limit` = 1,000,000, the backfilled default.
- The app holds only 174 order lines and 3 returns, so the order-based signals stay thin until
  orders go through the app. The debt and payment signals work from the uploaded invoices.

### A1. Order rhythm, fixed

- The alert fires **at the expected date** (`reorder_slack` default 1.0, owner).
- Only regular products count, your call:
  - ≥ `reorder_min_orders` (4) order days;
  - gaps with a coefficient of variation ≤ `reorder_regular_cv` (0.5).
- **One alert per pharmacy** (`reorder:{pharmacy}`) lists its late products: from the order rhythm,
  and from the shelf counts that run out.
- `other_source` stays per product.

**Order appointment («موعد الطلبية»), owner:**
- A new optional date on the pharmacy visit form, for any visit type except «طلبية جديدة». It goes
  into a new table `order_appointments`: log_id, pharmacy_id, rep user / id, date.
- While a future order appointment exists, the pharmacy's `reorder` alert is held.
- On the date, the Cycle Plan suggests the pharmacy (reason `reorder`, need_by = date).
- If the date has passed and no order (any status but rejected or refused) came after the visit, a
  `order_promise` warning appears: «وعدت بطلبية يوم X وما طلبت».
- An order closes it.

### A2. Credit limit (`credit_limit`)

- Owner chose option A: only pharmacies whose limit was changed from 1,000,000 (and is not null)
  are checked.
- Debt = the open invoices, matched by name keys.
- ≥ `credit_warn_pct` (80%) of the limit → warning; ≥ 100% → critical.
- It shows on the order screens (live flags) and on the Reports page.

### A3. Visits without a result (rep evaluation, reps tab, not customer alerts)

**Sales rep, for the month:**
- The share of his pharmacy visits that no order (any status but rejected or refused, created from
  the visit day to +`no_result_days` (3)) and no payment followed.
- The pharmacies he visited ≥3 times with no result.
- Badge «زيارات بدون نتيجة» when the share is ≥ 60% (your call).

**Scientific rep:**
- The share of his item visits (≥30 days old, with a pharmacy) that were not followed by that
  pharmacy's pull of the item.
- How many of his visits cannot be measured (no pharmacy or no item).

### A4. Returns

**Rate** = approved returns value (qty × product price) / sales value, over 90 days, per area, per
pharmacy and per rep.

**Where it shows:**
- Rankings on the customers tab: the top areas, pharmacies and reps.
- A returns rate on each rep card, with the badge «مرتجع عالي» at ≥ 2× the company rate.
- A `returns_high` alert for a pharmacy or an area at ≥ `returns_ratio` (2) × the company rate,
  with returns ≥ `returns_min_value` (50,000).

### A5. Bonus dependence

Per pharmacy, over 180 days, with ≥ 4 counted orders. A bonus order is one with gift units or a cash
bonus.
- **`bonus_only` (warning):** ≥ `bonus_share` (0.8) of its orders carry a bonus.
  - Reading: «تشتري بس بالبونص».
- **`bonus_not_needed` (positive):** at least 2 orders with a bonus and 2 without, and its order
  value without bonus is ≥ 80% of its value with bonus.
  - Reading: «البونص ما يفرق عندها — ممكن تقلله».

### A6. New customer did not come back (`new_customer_lost`)

- The pharmacy's first counted order ever was in the last 120 days, it has exactly one order, and
  it has been ≥ `new_customer_days` (30) since.
- Warning.

### A7. Weekly digest

- On Saturday (Baghdad time), the job sends each user whose role can view `reports` an in-app bell
  notification. It reuses `order_events`: kind `weekly_digest`, order_id 0.
- **Contents:** the counts per severity and the top three critical readings. Tapping it opens
  `/reports`.
- **Limits:** in-app only (no phone push or WhatsApp today). Once a week, guarded by the
  `report_job_runs` counts.

## Addendum 2026-12-01 (2): warn early, and filters

- **Reorder warns `lead_days` (5) before the expected date** (owner: «قبل لا يخلص الايتم بخمس ايام … علمود لا نخسر الزبون من شركة منافسة»).
  The cadence date is `last order + interval × reorder_slack`; the shelf date is the day stock runs out.
  Before that date the reading is «قرب موعد طلب N مواد (خلال X يوم)», after it «فات موعد طلب». Each product carries `due` and `days_left`, and the alert carries `past_due`.
- **Filters on the Reports page: one rep and/or one area**, on top of the caller's scope (`rep_id`, `area_id` on alerts, summary, reps, returns and area-products; `GET /area-options`).
  A rep filter keeps that rep's pharmacies' alerts plus the area alerts of his areas. An area filter keeps that area's alerts, pharmacies and the reps covering it.
