# Rep Performance Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A permission-guarded «أداء المندوب» report (screen + server PDF) under a new «التقارير الذكية» nav group, whose every figure comes from the functions the existing screens use.

**Architecture:** One backend service `services/rep_performance.py` assembles 11 sections from existing functions (cycle_day, leave_days, visit_integrity, rep_scorecard, month_achievement, debts scope); tips are fixed rules in `services/rep_performance_tips.py`; `routers/rep_performance.py` exposes summary / day / reps / pdf with server-side scoping; `services/rep_performance_pdf.py` draws the PDF with fpdf2 + uharfbuzz. Frontend: `src/pages/RepPerformancePage.tsx` + `src/api/repPerformanceApi.ts` + a nav dropdown fed by `SMART_REPORTS`.

**Tech Stack:** FastAPI, SQLAlchemy async, fpdf2 + uharfbuzz, Noto Naskh Arabic (OFL); React + TS + Tailwind + react-leaflet.

**Spec:** `docs/superpowers/specs/2026-12-29-rep-performance-report-design.md`

## Global Constraints
- Every figure must equal the existing screen's: call `month_adherence`/`adherence`, `compute_month`, `month_achievement`, `_appointments_kept`, `visit_flags`, `_names_for_request` — never re-derive.
- No new tables, no new columns, no change to existing rows. New scorecard keys go in `DEFAULTS` (key/value table).
- The 4 «مقترح» items never touch `compute_month`, `score_card`, closed snapshots or /rep-evaluation totals.
- Baghdad days (UTC+3); week starts Saturday; Friday off; custom range ≤ 62 days; default period = this week.
- Scope: admin or `rep_performance_all` → all reps; manager → assigned reps only (none assigned → nobody); rep/sales/scientific → self, no `tips` in the response; other roles → nobody without `rep_performance_all`.
- Feature defaults: `rep_performance_view` admin+manager, `rep_performance_export` admin+manager, `rep_performance_all` admin.
- Motion only outside `prefers-reduced-motion: reduce`; none in the PDF.
- PDF file name `أداء-المندوب_<الاسم>_<من>_<إلى>.pdf`; header (rep, period, export date) on every page; page number in the footer; no card/row split across pages.
- Git: work on branch `rep-performance` in both repos; stage explicit paths only (never `tools/phenix_sync/*`, never `-a`); push only the branch, never main/master, until the owner says «ثبت».
- Staging: STAGING=1, SMART_REPORTS_JOB=0, SCORECARD_JOB=0, CUSTOMER_STATUS_JOB=0, no OPENAI key, own JWT secret, CORS = preview origin, Vercel Deployment Protection on.
- Python: `/c/Users/topne/alpha_test_venv/Scripts/python.exe -X utf8`; tsc: `npx tsc -p tsconfig.app.json --noEmit` (only the 3 known DoctorVisitsPage errors allowed).

## Review Focus
1. A manager with zero assigned reps calls the summary with another rep's id → 403, and `/reps` returns `[]` (test in Task 4).
2. A period that spans 15-12/16-12 (before and after RULES_FROM) → integrity counts only from 16-12 and reports the pre-rules visit count apart (test in Task 3).
3. A customer due on several days of the period (collection carried to the next day) → due counted once (test in Task 3).
4. A rep with the view feature on → response has no `tips` keys anywhere, PDF has no tip lines (tests in Tasks 4 and 5).
5. A period entirely on a leave / holiday / Friday → adherence None (not 0%), days marked «إجازة»/«عطلة»/«جمعة» (test in Task 2).

---

### Task 1: Branches, packages, features, scorecard settings, staging guard

**Files:**
- Modify: `requirements.txt` (add `fpdf2>=2.7.9`, `uharfbuzz>=0.39`)
- Modify: `services/feature_permissions.py` (3 features)
- Modify: `services/scorecard_math.py` (`DEFAULTS` += `burst_count`=3, `burst_window_s`=300, `pw_collect_quality`=25, `pw_area`=25, `pw_market`=25, `pw_followup`=25, `market_hours`=6; `validate`: burst_count ≥ 1, burst_window_s > 0, market_hours > 0, the 4 pw_* sum to 100)
- Modify: `services/visit_integrity.py` (`visit_flags` reads burst_count / burst_window_s from `company_settings`)
- Create: `services/staging_guard.py`; Modify: `core/database.py` (install it), `main.py` (CUSTOMER_STATUS_JOB switch)
- Test: `tests/test_rep_performance_settings.py`

**Interfaces:**
- Produces: `staging_guard.install(sessionmaker_or_Session) -> None` — when `os.environ.get("STAGING") == "1"`, a `before_flush` listener expunges new `OrderEvents`, `SmartAlerts`, chat/message rows.
- Produces: settings keys above, readable via `rep_scorecard.company_settings(db)`.

- [ ] Step 1: `git checkout -b rep-performance` in alphairaq and in the frontend repo.
- [ ] Step 2: Write tests: `test_validate_rejects_pw_sum` (pw_* summing 90 → error), `test_defaults_have_new_keys`, `test_staging_guard_drops_events` (sqlite session, STAGING=1, add OrderEvents → flush → 0 rows; STAGING unset → 1 row).
- [ ] Step 3: Run `pytest tests/test_rep_performance_settings.py -v` → FAIL.
- [ ] Step 4: Implement; pip install fpdf2 uharfbuzz into the venv.
- [ ] Step 5: Run the test file + `pytest tests -q` → PASS.
- [ ] Step 6: Commit `requirements.txt services/feature_permissions.py services/scorecard_math.py services/visit_integrity.py services/staging_guard.py core/database.py main.py tests/test_rep_performance_settings.py`.

### Task 2: Period, scope and the day calendar

**Files:**
- Create: `services/rep_performance.py`
- Test: `tests/test_rep_performance_period.py`

**Interfaces:**
- Produces: `parse_period(kind: str, from_: Optional[str], to: Optional[str], today: date) -> tuple[date, date]` (kind ∈ day/week/month/range; week = Saturday..Friday containing today; range ≤ 62 days else HTTP 422 «الفترة أطول من 62 يوم»).
- Produces: `async visible_rep_ids(db, user) -> Optional[set[int]]` (None = all) and `async require_rep(db, user, rep_id) -> Representatives` (403 «هذا المندوب خارج صلاحياتك»).
- Produces: `async day_kinds(db, rep_id, first, last) -> dict[date, str]` with values `work` / `friday` / `holiday:<name>` / `leave`.

- [ ] Step 1: Tests: `test_week_starts_saturday` (today 2026-12-29 Tue → 2026-12-26..2027-01-01), `test_range_cap` (63 days → 422), `test_day_kinds_marks_friday_holiday_leave`, `test_manager_without_team_sees_nobody`, `test_rep_sees_only_self`, `test_all_feature_sees_everyone` (sqlite fixtures like tests/test_leave_days.py).
- [ ] Step 2: Run → FAIL. Step 3: implement (use `leave_days.off_days`, `holidays_between`, `get_customer_scope` rep_ids only for the manager case, `has_feature`). Step 4: Run → PASS. Step 5: Commit.

### Task 3: The 11 sections

**Files:**
- Modify: `services/rep_performance.py`
- Test: `tests/test_rep_performance_sections.py`

**Interfaces:**
- Consumes: Task 2 functions.
- Produces: `SECTIONS = ("plan","attendance","time","integrity","collection","owed","sales","followup","coverage","score","days")` and `async build(db, rep: Representatives, first: date, last: date, sections: set[str], today: date) -> dict` returning `{"rep":…, "period":…, "sections": {id: {"value", "details", "status", "data"}}, "days": [...]}`; each section's `status` ∈ green/yellow/red/none.
- Produces: `async day_detail(db, rep, day: date) -> dict` (`visits` ordered with time, pharmacy, type, collected, distance_m, flags; `points` for the map; `timeline`).
- Produces: `due_once(rows: list[tuple[str, float]]) -> float` (max per customer, then sum).
- Produces: `proposed(data) -> dict` the 4 «مقترح» items with weights from settings; never imported by rep_scorecard.

- [ ] Step 1: Tests: `test_due_once_takes_max_per_customer` ([("a",100),("a",80),("b",50)] → 150), `test_integrity_pre_rules_split` (visits on 15-12 and 16-12 → `pre_rules_visits`=1, checked=1), `test_adherence_none_on_leave_only_period`, `test_proposed_not_in_official_total` (build's score.total == compute_month total), `test_after_10pm_and_3min_gap`.
- [ ] Step 2: Run → FAIL. Step 3: implement each section per the spec's source list. Step 4: Run → PASS + full pytest. Step 5: Commit.

### Task 4: Tips and the router

**Files:**
- Create: `services/rep_performance_tips.py`, `routers/rep_performance.py`
- Modify: `main.py` / router registration (follow how `routers/leaves.py` is registered)
- Test: `tests/test_rep_performance_tips.py`

**Interfaces:**
- Produces: `RULES: list[dict]` (section, when: callable(data)->bool, text: str with `{placeholders}`) and `tips_for(section: str, data: dict) -> list[str]`.
- Produces endpoints under `/api/v1/reports/rep-performance`: `GET /reps`, `GET ""` (rep_id, period, from, to, sections), `GET /day` (rep_id, date), `GET /pdf` (Task 5). All require `rep_performance_view`; tips added only when the caller is not a rep/sales/scientific.

- [ ] Step 1: Tests for each brief example rule (adherence 40% → text contains the out-of-plan days; returns 30% → names the top product; no DV → «15% من علامته ضايعة»; start ≥ 2 h early → «اتفق وياه على وقت بداية ثابت»).
- [ ] Step 2: FAIL → implement → PASS → commit.

### Task 5: PDF

**Files:**
- Create: `services/rep_performance_pdf.py`, `assets/fonts/NotoNaskhArabic-Regular.ttf`, `assets/fonts/NotoNaskhArabic-Bold.ttf`, `assets/fonts/OFL.txt`
- Modify: `routers/rep_performance.py` (`GET /pdf`, needs `rep_performance_export`)
- Test: `tests/test_rep_performance_pdf.py`

**Interfaces:**
- Produces: `render(report: dict, exported_at: datetime) -> bytes` (fpdf2, `set_text_shaping(True)`, RTL, header/footer per page, `will_page_break` checks so a card/row never splits, table header repeats).

- [ ] Step 1: Tests: `test_pdf_starts_with_magic` (`%PDF`), `test_pdf_has_no_tip_text_for_rep_payload`, `test_filename_header` (endpoint sets `filename*=UTF-8''أداء-المندوب_…`).
- [ ] Step 2: FAIL → implement → PASS → render one sample to the scratchpad and look at it → commit.

### Task 6: Frontend — nav group, permissions, page

**Files:**
- Modify: `src/utils/types.ts` (3 FeatureIds, labels, group «التقارير»), `src/layouts/Layout.tsx` (`SMART_REPORTS` array + dropdown group «التقارير الذكية»; group hidden when no item allowed), `src/App.tsx` (route `/reports/rep-performance`)
- Create: `src/api/repPerformanceApi.ts`, `src/pages/RepPerformancePage.tsx`, `src/components/repPerformance/*` (Filters, SectionPicker, Card, ScoreTable, DaysTable, DayDetail with react-leaflet, TrendChart with recharts), `src/styles/repPerformance.css` (motion inside `@media (prefers-reduced-motion: no-preference)`)
- Modify: `src/pages/DebtsPage.tsx` (request-id guard: drop answers of an older filter)
- Modify: `src/pages/RepEvaluationPage.tsx` settings (burst fields + «بنود مقترحة»)

- [ ] Step 1: Implement; URL params `rep, period, from, to, sections` read on load and written on change; section choice also in localStorage `rep_perf_sections`; «ما عندك صلاحية» on 403; PDF button only with export feature (downloads the blob with the server file name).
- [ ] Step 2: `npx tsc -p tsconfig.app.json --noEmit` → only the 3 known errors.
- [ ] Step 3: Commit explicit paths.

### Task 7: Local end-to-end check

- [ ] Step 1: Restart the harness (TaskStop the old task first); seed: mgr with team, a second manager with none, rep with feature on/off.
- [ ] Step 2: `$S/rep_perf_http_test.py`: 4 accounts × (reps list, summary for own/other rep, day, pdf) → expected 200/403; rep payload has no `tips`; PDF `%PDF`. Expected: `FAILS none`.
- [ ] Step 3: Browser on `alpha-group-frontend-local` (5174): admin opens the report, picks sections, opens a day, exports PDF; iPad viewport (768×1024) and mobile; reduced-motion emulation.

### Task 8: Staging and the Ali Faiz check

- [ ] Step 1: Neon branch of production (via `npx neonctl` after the owner signs in once, or the owner creates it in the Neon console and pastes it into Railway himself).
- [ ] Step 2: Railway environment «staging» with the branch's DATABASE_URL, STAGING=1, the job switches, new JWT secret, no OPENAI key, CORS = preview origin; deploy branch `rep-performance`.
- [ ] Step 3: Push both branches; Vercel preview for `rep-performance` with `VITE_API_BASE_URL` = staging backend (Preview env, that branch only); Deployment Protection on.
- [ ] Step 4: On staging, Ali Faiz December 2026 must show: adherence 26.5% (58/223); 28/12 18/23 + 1 unplanned; score 51.6; debts 80,613,545 on 171; net 2,266,400 of 9,635,000; appointments 25/46; trusted 113/126; month visits 283, 126 under the rules. Record matches / mismatches with the reason.
- [ ] Step 5: Report to the owner in the order of the brief's section 11, with the preview link.
