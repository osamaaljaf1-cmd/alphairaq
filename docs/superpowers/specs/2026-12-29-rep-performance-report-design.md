# Rep Performance Report («أداء المندوب») — design

Date: 2026-12-29. Owner brief: pasted 2026-12-29 (sections 0-11) + «الألوان أكثر تفاعلية، وقائمة منسدلة
بأقسام التقرير: الكل أو أي مجموعة، تطلع بالشاشة وبالـ PDF».

## Intent
A manager opens one page and sees, for one rep and one period, everything that explains his month:
plan adherence, attendance, time in the market, visit integrity, collection, what he still owes, sales,
follow-ups, coverage by class, the official score — and a fixed-rule tip under each card telling the
manager what to do next. The same report exports to an Arabic PDF made on the server so it looks the
same on iPad and phone.

## Goals
- Every number equals the number on the existing screen it comes from (same function, no second formula).
- Server-side permission checks (API and queries), not just hidden buttons.
- Fast on iPad/phone: the summary comes in one request; a day's detail loads only when the day is opened.
- Section picker: «الكل» or any subset; applies on screen and to the PDF.

## Non-goals
- No AI text. Tips come from fixed rules in one file.
- The 4 proposed items never enter the official score until the owner approves.
- No change to existing data. No new tables (see Data).

## Anti-goals
- A figure that differs from /cycle-plan, /rep-evaluation, /target or /debts for the same rep and period.
- A rep seeing manager tips, another rep's report, or the report at all while his permission is off.

## Approaches (decided)
PDF engine — options considered:
1. **fpdf2 + uharfbuzz** (chosen by the owner, 2026-12-29): pip-only, no system libraries on Railway,
   real Arabic shaping and RTL; layout drawn in Python with an embedded font.
2. WeasyPrint: HTML/CSS fidelity, but needs Pango system libraries on Railway (deploy risk).
3. Headless Chromium: exact screen copy, ~300 MB, slow.
The map is not drawn in the PDF: the day's ordered visit list stands in for it (allowed by the brief).

Staging (approved 2026-12-29): a Railway environment «staging» (same service, branch
`rep-performance`), its DATABASE_URL pointing at a Neon branch copied from production, and a Vercel
preview of the frontend branch `rep-performance` whose API base is the staging backend. Nothing goes to
main/master until the owner says «ثبت».
Protection (owner's change 2026-12-29): the preview sits behind Vercel Deployment Protection (Vercel
login) on top of the app's own login; the staging backend has its own JWT secret (production tokens do
not work there) and CORS only for the preview origin. Nothing leaves staging and nothing reaches a rep:
SMART_REPORTS_JOB=0, SCORECARD_JOB=0, a new CUSTOMER_STATUS_JOB=0 switch, no OPENAI key, and a new
STAGING=1 flag under which the bell / alert writers write nothing. The code has no SMS / e-mail / push
senders (WhatsApp is a wa.me link the user opens himself).

## Where it lives
- Nav: «Smart Report» becomes a dropdown group «التقارير الذكية». Items come from one array
  `SMART_REPORTS = [{label, path, permission}]`:
  1. «Smart Report» → /reports (page unchanged, permission page `reports`);
  2. «أداء المندوب» → /reports/rep-performance (feature `rep_performance_view`).
  An item shows only if its permission is held; the whole group hides when none is.
- URL: `/reports/rep-performance?rep=<id>&from=YYYY-MM-DD&to=YYYY-MM-DD&sections=a,b,c`.
  Opening the URL without permission shows «ما عندك صلاحية».

## Permissions
Three new features in `services/feature_permissions.FEATURES` (rows in the Permissions matrix, seeded at
startup like the others):
- `rep_performance_view` «عرض تقرير أداء المندوب»: admin, manager ON; rep/sales/scientific OFF.
- `rep_performance_export` «تصدير تقرير أداء المندوب PDF»: admin, manager ON; others OFF.
- `rep_performance_all` «يشوف كل المندوبين بتقرير الأداء»: admin ON; the owner ticks it for the sales
  manager (there is no «مدير مبيعات» role in the data).
Who sees whom (checked in every endpoint):
- admin, and anyone holding `rep_performance_all`: every rep.
- manager without it: only the reps assigned to him (user_assignments). A manager with NO reps assigned
  sees nobody (owner's change 2026-12-29 — unlike the fail-open rule of other screens).
- rep / sales / scientific with the view feature switched on: himself only, and the response carries no
  tips (`tips` stripped on the server, not hidden in the UI).
- any other role given the view feature: nobody unless it also holds `rep_performance_all`.

## Period
Filters: rep (by permission), period type day / week / month / custom range; default = this week.
Baghdad days (UTC+3), week starts Saturday, Friday is off. Custom range capped at 62 days.

## Sections (ids used by the picker, the API and the PDF)
Each card: big number, details, coloured mark (green/yellow/red/grey), manager tip.

1. `plan` السايكل بلان — adherence % = kept ÷ planned (services/cycle_day.adherence over the days of the
   period, leave days dropped exactly as month_adherence does); in-plan done, unplanned (الطارئة, the
   day screen's unplanned visits), customers visited of all territory accounts, visits of planned.
2. `attendance` الدوام والإجازات — approved leave days in period (services/leave_days.leave_days_of),
   company holidays (holidays_between), expected working days (rep_working_days: no Fridays, holidays,
   leave), actual days worked (a day with ≥1 visit), absent days without leave = expected days, up to
   yesterday, with no visit.
3. `time` مدة العمل — mean hours first→last visit on worked days; mean «بدأ اليوم» time
   (cycle_days.started_at); days where «بدأ اليوم» was ≥2 h before the first visit.
4. `integrity` النزاهة — from services/visit_integrity.visit_flags (radius = scorecard setting
   gps_radius_m): trusted visits, each visit's distance, no-location, burst (count and window become
   scorecard settings `burst_count`=3, `burst_window_s`=300, used by visit_flags), visits ≤3 min after the
   previous one, visits after 22:00, collection visits with no payment that day, shelf counts. The period
   part before 16-12-2026 (RULES_FROM) is shown as «قبل بدء قواعد الفحص» with its raw visit count.
5. `collection` الاستحصال — collected (payments.net_received, not canceled) vs due; due = each customer
   with a collection item or appointment in the period, his remaining debt counted ONCE (the largest
   due seen in the period, not summed per day); discounts (payments.discount); appointment adherence
   (reports._appointments_kept, the evaluation's own figure).
6. `owed` الباقي عليه — his customers' total remaining debt, overdue part (invoice older than the cycle
   setting credit_days), number of debtors, unpaid invoices — the same scope and sums as /debts with the
   rep filter (debts._names_for_request / get_rep_scope). Also: fix on /debts — late answers of an older
   filter are dropped (request id guard) so company-wide returns never overwrite a rep's view.
7. `sales` المبيعات — sold before returns (printed orders, coaching_insights printed-day rule), returns
   and their % of sold (services/metrics.returns_rows, charged to who entered them), net vs target
   (month_achievement; for a period shorter than the month the target is pro-rated by working days and
   labelled «تاركت الفترة»), orders count, focus products (qty targets and achievement %).
8. `followup` المتابعة — collection appointments kept of all, collection visits that brought money or a
   payment date (payment that day, or a CollectionAppointments row / outcome payment_promise), planned
   customers not visited, overdue A/B accounts that he then visited.
9. `coverage` التصنيف والتغطية — his A/B/C counts (customer_classification.classify), A and B coverage,
   required frequency per class from cycle settings (required_per_month), his visits by class in the
   period, A customers not visited (names).
10. `score` التقييم — the official total from rep_scorecard.compute_month for the month the period ends
    in (same weights, gate, redistribution), a table of every part with weight and score, colour green ≥
    80 / yellow 65-79 / red < 65 (the scorecard's green_min / yellow_min), and the last closed month
    (closed_rows) beside it. Below, 4 items marked «مقترح», outside the official total:
    a) collection-visit quality = collection visits with money or payment date ÷ all collection visits;
    b) area adherence = worked days whose most visits fell in that day's weekly-plan area ÷ worked days;
    c) time in market = mean first→last hours ÷ `market_hours` (6);
    d) follow-up closing = payment appointments closed (kept or dismissed) ÷ all appointments.
    These 4 are computed by the report only: compute_month, the closed snapshots and /rep-evaluation are
    untouched (owner's change 2026-12-29). Weights and limits: new scorecard settings `pw_collect_quality`, `pw_area`, `pw_market`, `pw_followup`
    (25 each), `market_hours`=6, shown in the evaluation settings under «بنود مقترحة».
11. `days` يوم بيوم — one row per day: plan area (+ mark when most visits were in another area),
    in-plan/planned, adherence %, unplanned, day started, first/last visit and length, due, collected,
    orders, red mark + reason when odd. Leave = «إجازة», holiday = «عطلة», Friday = «جمعة», none counted.
    Tapping a day loads its detail (separate request): the ordered visits on the same map component as
    /rep-activity-map, a timeline, and the visit list (time, pharmacy, type, collected, distance),
    doubtful ones in red. Under the table a simple chart of adherence and collection by day.

Picker: a dropdown with «الكل» and the 11 sections; the choice is remembered per browser and put in the
URL; the PDF button sends the same `sections`.

## Manager tips
`services/rep_performance_tips.py` holds every rule as data (condition on the section's numbers + Arabic
text with placeholders). Examples from the brief (adherence < 50%, collection visits without money >
50%, A customers not visited, returns > 25% of sold, no Double Visit this month → «15% من علامته ضايعة»,
«بدأ اليوم» ≥ 2 h before first visit). Never sent to a rep.

## Colours
One palette: green / amber / red / grey (no data) with soft tinted card backgrounds; cards lift on hover
and tap, the mark pulses once when the number is red, progress bars animate in, the day table's odd days
glow red, the selected day stays highlighted. All motion (lift, pulse, bar fill) is off under
`prefers-reduced-motion: reduce` (owner's change 2026-12-29). The PDF has the same colours and no motion.

## API (backend, prefix /api/v1/reports/rep-performance)
- `GET /reps` — the reps the caller may open.
- `GET ?rep_id&from&to&sections` — the summary (all chosen sections + the day rows, no visit lists).
- `GET /day?rep_id&date` — one day's visits, timeline and map points.
- `GET /pdf?rep_id&from&to&sections` — needs `rep_performance_export`; file name
  `أداء-المندوب_<الاسم>_<من>_<إلى>.pdf` (RFC 5987 filename*). Arabic RTL with embedded
  Noto Naskh Arabic (OFL, shipped in the repo), every page headed with rep name, period, export date,
  footer page number; cards and table rows never split across pages (table header repeats).

## Data
No new tables or columns. New scorecard setting keys live in the existing key/value table
rep_scorecard_settings (defaults in code). New Python packages: fpdf2, uharfbuzz (approved).

## Not buildable from today's data (reported, not built)
- order promises (not saved); objections only from 27-12 (no-order reason, competitor); orders per visit
  only by same pharmacy + same day (labelled approximate); visit results / start-end times only from
  27-12. Suggested to save: an order promise in the visit result, and the visit id on an order made from
  a visit.

## Tests
- pytest: tips rules, due-once collection, period/day classification (Friday, holiday, leave), section
  filtering, permission scoping.
- Local HTTP test on the harness: 4 accounts (admin, manager, supervisor = manager with assignments, rep
  with/without the feature), 403s, tips stripped for a rep, PDF returns application/pdf and opens.
- Staging (Neon copy of production): Ali Faiz, December 2026 must show adherence 26.5% (58/223), 28/12
  18/23 + 1 unplanned, score 51.6, debts 80,613,545 on 171, net 2,266,400 of 9,635,000, appointments
  25/46, trusted 113/126 (+ 283 month visits, 126 under the rules).
- PDF opened on an iPad viewport (preview) and checked visually.

## Left to the builder
Card layout details, chart drawing (inline SVG), exact tip wording beyond the brief's examples, the PDF's
visual layout within the rules above.
