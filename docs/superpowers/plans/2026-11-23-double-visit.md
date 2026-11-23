# Double Visit (Field Coaching) — Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A manager runs a one-day coaching session with a rep on pharmacy visits: pre-visit brief + day plan, joint check-in proven by a rotating QR scanned by the manager, a ≤2-minute scorecard per visit (offline-safe), an end-of-day report, and the rep's sign-off that locks it.

**Architecture:** Three new backend tables (`coaching_sessions`, `coaching_visits`, `coaching_options`) behind one router `routers/coaching.py`, with pure helpers for scoring and QR signing and one service for the brief. The frontend adds a `coaching` page (manager home, start flow, active session, summary; rep report + sign), a global banner for reps with the "Check-in مع المدير" QR, a QR scanner (`jsqr`), and a localStorage queue that replays manager writes when the network returns.

**Tech Stack:** FastAPI + async SQLAlchemy (backend `C:\Users\topne\OneDrive\Documents\GitHub\alphairaq`, branch main); React + TS + Vite (frontend `C:\Users\topne\OneDrive\Documents\GitHub\atmos-export\app\frontend`, branch master); WebCrypto HMAC; `jsqr`.

**Spec:** `docs/superpowers/specs/2026-11-23-double-visit-design.md`

## Global Constraints

- Pharmacies only; no doctors. No Web Push. No manual-code fallback: no QR scan ⇒ no double-visit visit.
- The rep's normal-day flow must not change at all; the check-in button exists only while the rep has an `active` session today.
- Days are Baghdad days: `timezone(timedelta(hours=3))`.
- QR rotates every 30 s; accepted window = scan window ±1. GPS distance > 50 m ⇒ flag `far`; either side without GPS ⇒ flag `no_gps`; otherwise `qr`.
- Per-visit criteria keys/labels (default options): `prep` التحضير المسبق, `shelf` جرد الرف والصلاحيات, `negotiation` التفاوض والبيع (البونص والكميات), `collection` تحصيل الديون, `closing` الإغلاق بطلبية. Day-level criterion: `route_time` إدارة الوقت والالتزام بالمسار.
- Manager roles per visit: `observer` مراقب فقط, `partial` تدخل جزئي, `model` نموذج عملي. `model` visits are shown but excluded from the rep's score.
- Score % = mean of 1–5 scores ÷ 5 × 100 (one decimal). Colors: < 60 red, 60–80 orange, > 80 green.
- Session status: `active` → `ended` → `sent` → `signed_off`. One `active` session per manager. Ratings are writable only while `active`/`ended`; everything is read-only once `sent` (server returns 409).
- Unsigned 3 days after `sent` ⇒ `signoff_overdue: true`.
- Overdue debt (designer's call, no such status exists in the backend today) = `remaining_amount > 0.005` and invoice age (`invoice_date`, else `created_at`) > 60 days.
- Sales use the printed-date rule: statuses `printed/delivering/delivered`, day = `coalesce(printed_at, created_at)`; approved returns subtracted at product price.
- Tables are new only (`create_all` does not alter existing tables).
- Both `package-lock.json` and `pnpm-lock.yaml` must be updated together when adding `jsqr`.
- All work stays local; push only when the user says «ثبّت». Never push `tools/phenix_sync/*`.
- Tests follow project convention: no in-repo suite; httpx scripts in the scratchpad against the local harness (port 8000, password `test1234`: `mgr` manager of rep 2, `repa` = rep 2 user `local_ra`, `accounting`).

## Review Focus

1. Manager scans offline, rates, reconnects hours later ⇒ join + rating replay in order and the QR still verifies (window judged against device `scanned_at`, not server time). Test in Task 3.
2. Same queued join/rating sent twice (retry after timeout) ⇒ one visit row, no duplicate. Test in Task 3.
3. Rep's own pharmacy-visit log saved before or after the manager's rating ⇒ linked either way. Test in Task 4.
4. A manager tries to coach a rep outside their team, or a second rep tries to sign someone else's report ⇒ 403. Test in Task 2/4.
5. Rep's phone without `crypto.subtle` (http, old browser) ⇒ clear Arabic error instead of a blank QR. Covered in Task 7.

---

### Task 1: Models, options and pure helpers

**Files:**
- Create: `models/coaching.py`
- Create: `services/coaching_scoring.py`
- Create: `services/coaching_qr.py`
- Modify: `routers/migrate.py` (`_SEED_PAGES` += `"coaching"`, `_INHERIT_FROM["coaching"] = "target"`), `routers/custom_roles.py` (`_ALL_PAGES` += `"coaching"`)
- Test: `<scratchpad>/coaching_unit_test.py`

**Interfaces:**
- Produces:
  - `Coaching_sessions` (`coaching_sessions`): `id`, `manager_user_id: str`, `manager_rep_id: int|None`, `representative_id: int`, `rep_user_id: str`, `session_date: str (YYYY-MM-DD Baghdad)`, `status: str`, `started_at`, `ended_at`, `sent_at`, `signed_off_at` (tz DateTime), `brief_json: str`, `plan_json: str`, `route_time_score: int|None`, `overall_pct: float|None`, `strengths_json: str|None`, `development_area: str|None`, `development_note: str|None`, `rep_comment: str|None`, `session_secret: str`.
  - `Coaching_visits` (`coaching_visits`): `id`, `session_id: int (index)`, `visit_uuid: str (unique)`, `pharmacy_id: int`, `pharmacy_name: str|None`, `checkin_at`, `scanned_at` (tz DateTime), `rep_lat/rep_lng/rep_acc`, `mgr_lat/mgr_lng/mgr_acc: float|None`, `distance_m: float|None`, `verification: str|None ('qr'|'far'|'no_gps')`, `manager_role: str|None`, `scores_json: str|None`, `note: str|None`, `rep_activity_log_id: int|None`, `rated_at`.
  - `Coaching_options` (`coaching_options`): `id`, `kind: str ('criterion'|'strength'|'development'|'goal')`, `key: str`, `label: str`, `sort: int`, `active: bool`. Unique (`kind`,`key`).
  - `DEFAULT_OPTIONS: list[tuple[kind, key, label]]` in `models/coaching.py` — criteria per Global Constraints; goals `push_product` دفع مادة, `collect_debt` تحصيل دين, `order` طلبية, `other` أخرى; strengths and development areas default to the 6 criterion labels.
  - `score_pct(values: list[int]) -> float|None`
  - `summarize(visits: list[dict], route_time_score: int|None, criteria: list[str]) -> dict` — each visit dict `{manager_role, scores: {key:int}}`; returns `{overall_pct, per_criterion: {key: avg|None}, top: key|None, lowest: key|None, counted_visits: int}`.
  - `qr_message(session_id, visit_uuid, pharmacy_id, window) -> str` = `f"dv1|{session_id}|{visit_uuid}|{pharmacy_id}|{window}"`
  - `qr_sign(secret: str, message: str) -> str` = first 16 hex of HMAC-SHA256(secret, message)
  - `parse_and_verify(payload: str, secret_for: Callable[[int], str|None], scanned_at: datetime) -> QrData` raising `ValueError` with an Arabic message; `QrData(session_id, visit_uuid, pharmacy_id, window)`.
  - `haversine_m(lat1, lng1, lat2, lng2) -> float`, `verification_flag(rep, mgr) -> str`.

- [ ] **Step 1: Write the failing unit test** (`coaching_unit_test.py`, run from backend dir with `sys.path.insert(0, ".")`):

```python
assert score_pct([5,5,4]) == 93.3 and score_pct([]) is None
s = summarize([{"manager_role":"observer","scores":{"prep":5,"closing":2}},
               {"manager_role":"model","scores":{"prep":1,"closing":1}}], 4, ["prep","closing"])
assert s["counted_visits"] == 1 and s["per_criterion"] == {"prep":5.0,"closing":2.0}
assert s["overall_pct"] == 73.3 and s["top"] == "prep" and s["lowest"] == "closing"   # (5+2+4)/3/5
msg = qr_message(7, "u-1", 12, 1000); sig = qr_sign("sec", msg)
t = datetime.fromtimestamp(1001*30, timezone.utc)
assert parse_and_verify(f"{msg}|{sig}", lambda sid: "sec", t).pharmacy_id == 12          # window ±1 ok
for bad in (f"{msg}|{'0'*16}", f"{msg}|{sig}x"):
    try: parse_and_verify(bad, lambda sid: "sec", t); raise SystemExit("accepted bad sig")
    except ValueError: pass
late = datetime.fromtimestamp(1003*30, timezone.utc)
try: parse_and_verify(f"{msg}|{sig}", lambda sid: "sec", late); raise SystemExit("accepted stale")
except ValueError: pass
assert verification_flag((33.3,44.4),(33.3,44.4)) == "qr"
assert verification_flag((33.3,44.4),(33.31,44.4)) == "far"      # ~1.1 km
assert verification_flag((33.3,44.4),(None,None)) == "no_gps"
print("ok")
```

- [ ] **Step 2: Run, expect ImportError** — `/c/Users/topne/alpha_test_venv/Scripts/python.exe -X utf8 <scratchpad>/coaching_unit_test.py`
- [ ] **Step 3: Implement** the three files and the page-list edits. `summarize` ignores `model` visits and missing keys; `top`/`lowest` over `per_criterion` plus `route_time` when given (ties: first in `criteria` order). Use `hmac.compare_digest`.
- [ ] **Step 4: Run, expect `ok`.**
- [ ] **Step 5: Commit** (local only) `feat(coaching): models, scoring and QR helpers`.

### Task 2: Brief, team and session start

**Files:**
- Create: `services/coaching_brief.py`
- Create: `routers/coaching.py` (prefix `/api/v1/coaching`)
- Create: `<scratchpad>/run_harness_coaching.py` (exec `run_harness_edit.py` source, plus seed: 2 areas linked to rep 2, 4 pharmacies in them, debts for 2 of them — one 90 days old (overdue), one 10 days old — product targets for rep 2 this month on products 1 and 2, overall target 100000)
- Test: `<scratchpad>/coaching_api_test.py`

**Interfaces:**
- Consumes: Task 1 models; `get_customer_scope`, `_areas_for_reps` (services/area_scope.py), `name_sql` (services/customer_names.py), `COUNTED_ORDER_STATUSES`, `_BAGHDAD` (routers/rep_targets.py), `require_view_any`, `resolve_user_role`.
- Produces:
  - `build_brief(db, representative_id: int, now: datetime) -> dict` = `{target_pct: float|None, net_sales: float, target_amount: float|None, lagging: [{product_id, name, target_qty, achieved_qty, pct, expected_pct}] (≤3, by largest expected_pct − pct > 0), overdue_customers: [{pharmacy_id|None, name, overdue_amount, oldest_days}] (≤5, by amount), last_development: {area, note, session_date}|None, area_pharmacies: [{id, name, overdue_amount|None, missing_products: [name]}] (overdue first, then by name)}`. `expected_pct` = day-of-month ÷ days-in-month × 100. `missing_products` = lagging products with no counted order line for that pharmacy this month.
  - `GET /team` → `[{representative_id, name, user_id}]`: the caller's scope `rep_ids` (unrestricted ⇒ all reps with role `rep`).
  - `GET /brief?representative_id=` → `build_brief(...)`.
  - `POST /sessions {representative_id, plan: [{pharmacy_id, goal: key, note?}]}` → session dict (`id, status, session_date, brief, plan, representative_id, rep_name`). Server builds `brief` itself and generates `session_secret = secrets.token_hex(16)` (never returned to the manager).
  - `GET /options` → `{criterion:[…], strength:[…], development:[…], goal:[…]}` each `{key,label}`; seeds `DEFAULT_OPTIONS` on first call when the table is empty.
  - `PUT /options {kind, items: [{key, label, active}]}` (role `admin` only, else 403) → replaces that kind's labels/order/active flags; keys of existing rows are never deleted (old reports keep their labels).
  - Helper `_require_coach(db, user, representative_id)`: `require_view_any(("coaching",))`; role `rep` ⇒ 403; rep not in caller scope ⇒ 403.

- [ ] **Step 1: Write failing API tests** (login as `mgr`, `repa`, `accounting`):
  - `GET /team` as mgr ⇒ exactly `[2]`.
  - `GET /brief?representative_id=2` ⇒ `overdue_customers` has 1 entry (the 90-day one), `lagging` non-empty and sorted, `area_pharmacies[0]` is the overdue pharmacy.
  - `POST /sessions` as mgr for rep 2 ⇒ 200, `status == "active"`, response has no `session_secret`; second POST ⇒ 409.
  - `POST /sessions` as mgr for rep 3 ⇒ 403; as repa ⇒ 403.
  - `GET /options` ⇒ 5 criteria in the Global Constraints order.
  - `PUT /options` as mgr ⇒ 403; as admin renaming `closing` ⇒ `GET /options` shows the new label.
- [ ] **Step 2: Run, expect 404s.** Start harness: `HARNESS_DB=<scratch>/harness60.db JWT_SECRET_KEY=testsecret JWT_ALGORITHM=HS256 JWT_EXPIRE_MINUTES=600 python -X utf8 <scratch>/run_harness_coaching.py` (stop the old harness on port 8000 first).
- [ ] **Step 3: Implement** `build_brief` and the endpoints. Debt↔pharmacy matching by `name_sql` on both names (NBSP-safe).
- [ ] **Step 4: Run, expect all pass.**
- [ ] **Step 5: Commit** `feat(coaching): brief, team, session start`.

### Task 3: Check-in, join and rating (offline-safe, idempotent)

**Files:** Modify `routers/coaching.py`; Test: extend `coaching_api_test.py`.

**Interfaces:**
- Produces:
  - `GET /mine/active` (rep) → `{session_id, manager_name, session_secret, plan, pharmacies:[{id,name}]}` or `null`. Only the session's rep receives `session_secret`.
  - `POST /visits/checkin {session_id, visit_uuid, pharmacy_id, checkin_at, lat?, lng?, acc?}` (rep of that session, session `active`) → visit. Upsert by `visit_uuid`.
  - `POST /visits/join {qr, scanned_at, lat?, lng?, acc?}` (manager of that session) → visit `{visit_uuid, pharmacy_id, pharmacy_name, verification, distance_m}`. Verifies via `parse_and_verify(qr, secret_for, scanned_at)`; also rejects `scanned_at` outside the session date (Baghdad) or in the future (> server now + 5 min). Upsert by `visit_uuid` (creates the row if the rep's check-in has not arrived yet). Recomputes `verification` whenever both sides' positions are known.
  - `PUT /visits/{visit_uuid}/rating {manager_role, scores:{key:1..5}, note?}` (manager) → visit. 409 when session is `sent`/`signed_off`; 422 on unknown role, unknown key or value outside 1–5; 404 if the visit has not been joined.
  - `GET /visits/{visit_uuid}/status` (rep or manager) → `{joined: bool}` for the rep's QR screen poll.

- [ ] **Step 1: Failing tests** (build QR in the test with `qr_message`/`qr_sign` using the secret from `/mine/active`):
  - repa `GET /mine/active` ⇒ has secret; mgr calling it ⇒ `null`.
  - Join before check-in ⇒ 200 and creates the visit; later check-in with rep GPS 10 m away ⇒ `verification == "qr"`; another visit with rep GPS 2 km away ⇒ `"far"`; no GPS ⇒ `"no_gps"`.
  - Join with `scanned_at` 3 hours ago and a QR of that time window ⇒ 200 (offline replay).
  - Same join posted twice ⇒ one row (count via `GET /sessions/{id}` in Task 4 or a direct DB check).
  - Tampered QR ⇒ 400 with Arabic detail; QR scanned by `accounting` ⇒ 403.
  - Rating twice ⇒ second overwrites; score 6 ⇒ 422.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run, expect pass.**
- [ ] **Step 5: Commit** `feat(coaching): QR joint check-in and ratings`.

### Task 4: Session detail, end, send, sign, lists, notifications

**Files:** Modify `routers/coaching.py`; Test: extend `coaching_api_test.py`.

**Interfaces:**
- Produces:
  - `GET /sessions/{id}` → `{…session, brief, plan, visits:[{…visit, scores, rep_visit_logged: bool, had_order: bool}], summary: summarize(...), last_month_pct: float|None, signoff_overdue: bool}`. Before responding, link unlinked visits: newest `activity_logs` row with `type='pharmacy_visit'`, `user_id = rep_user_id`, same `pharmacy_id`, same Baghdad day ⇒ store `rep_activity_log_id`. `had_order` = an order for that pharmacy by that rep created that Baghdad day. `last_month_pct` = mean `overall_pct` of the same rep's `sent`/`signed_off` sessions in the previous calendar month.
  - `GET /sessions?status=` → list `{id, session_date, status, representative_id, rep_name, manager_name, overall_pct, signoff_overdue}`. Manager: own sessions; rep: sessions where they are the rep; others with `coaching` view: all.
  - `POST /sessions/{id}/end {route_time_score: 1..5}` (manager, `active`) → detail; sets `ended`, `overall_pct`.
  - `POST /sessions/{id}/send {strengths: [key, key], development_area: key, development_note}` (manager, `ended`) → exactly 2 distinct strength keys and 1 development key from options, note required; sets `sent`.
  - `POST /sessions/{id}/sign {comment?}` (the session's rep, `sent`) → `signed_off`.
  - `GET /notifications` → `[{kind: 'session_started'|'report_ready', session_id, text, at}]` for the caller as rep: active session today; `sent` sessions not yet signed.
- [ ] **Step 1: Failing tests:**
  - rep saves a normal pharmacy visit (`POST /api/v1/entities/activity_logs/pharmacy-visit`) **after** rating ⇒ detail shows `rep_visit_logged: true`; one logged **before** check-in also links.
  - `model` visit excluded from `summary.counted_visits`.
  - end ⇒ `ended`; rating afterwards still allowed; send with 1 strength ⇒ 422; send ok ⇒ `sent`; rating after send ⇒ 409; end/send again ⇒ 409.
  - sign by `mgr` ⇒ 403; by repa ⇒ `signed_off`; sign again ⇒ 409.
  - repa `/notifications` while active ⇒ `session_started`; after send ⇒ `report_ready`; after sign ⇒ empty.
  - `signoff_overdue` true when `sent_at` forced to 4 days ago (direct DB update in the test).
- [ ] **Step 2: Run, expect failures.**  - [ ] **Step 3: Implement.**  - [ ] **Step 4: Run, expect pass.**
- [ ] **Step 5: Commit** `feat(coaching): session report, sign-off and notifications`.

### Task 5: Frontend plumbing — API, QR signing, offline queue, page registration

**Files:**
- Create: `src/api/coachingApi.ts`, `src/utils/coachingQr.ts`, `src/utils/coachingQueue.ts`
- Modify: `src/utils/types.ts` (`PageId` += `'coaching'`), `src/pages/Permissions.tsx` (`PAGES` += `'coaching'`, label «الزيارة المزدوجة»), `src/layouts/Layout.tsx` (nav `{ path: '/coaching', label: 'الزيارة المزدوجة', pageId: 'coaching' }`, icon `Users2`), `src/App.tsx` (route `/coaching` inside `PermissionRoute pageId="coaching"`)

**Interfaces:**
- Produces:
  - `coachingApi` typed wrappers for every Task 2–4 endpoint.
  - `qrWindow(ms = Date.now()) => Math.floor(ms / 30000)`; `async buildQrPayload(secret, sessionId, visitUuid, pharmacyId, window) => string` — same format as backend (`dv1|…|sig16hex`) using `crypto.subtle` HMAC-SHA256; throws `Error('المتصفح لا يدعم التشفير المطلوب')` when `crypto.subtle` is missing.
  - `enqueue(op: {kind: 'join'|'rating', visitUuid, body})`, `flush(): Promise<void>` (in order; stop at first network error; drop on 4xx except 409 kept with an error flag), `pending(): op[]`; storage key `coaching_queue_v1`; `flush` called on `online` event and every 30 s while items exist.
- [ ] **Step 1:** Write a tiny Node check `<scratchpad>/coaching_qr_check.mjs` that imports the same algorithm and asserts the signature equals Python's `qr_sign("sec", "dv1|7|u-1|12|1000")` (print it from Python first).
- [ ] **Step 2:** Implement; run the check; `npx tsc -p tsconfig.app.json --noEmit` filtered to the changed files shows no errors.
- [ ] **Step 3: Commit** `feat(coaching): api, QR signing, offline queue, page registration`.

### Task 6: Manager screens

**Files:**
- Create: `src/pages/CoachingPage.tsx` (lists + routing between views), `src/components/coaching/StartSessionDialog.tsx` (rep picker → `BriefCard` → plan picker → start), `src/components/coaching/BriefCard.tsx`, `src/components/coaching/QrScanner.tsx` (camera `facingMode: 'environment'` + `jsqr` on a canvas every ~200 ms; stops the stream on close), `src/components/coaching/ScoreCard.tsx`, `src/components/coaching/SessionSummary.tsx`, `src/components/coaching/ScoreBadge.tsx` (color rule)
- Modify: `package.json`, `package-lock.json`, `pnpm-lock.yaml` (add `jsqr` — run both `npm install jsqr` and `pnpm add jsqr`, confirm both locks changed)

**Behavior pinned by the spec:**
- Home: FAB `+ بدء زيارة مزدوجة`; tabs نشطة / بانتظار التوقيع / مكتملة; `signoff_overdue` shows «بانتظار توقيع المندوب» in orange.
- Active session: big button `مسح QR المندوب` ⇒ `QrScanner` ⇒ on decode: build join body locally, `enqueue({kind:'join'})`, open `ScoreCard` immediately (no wait for the network). Plan list shows each pharmacy's goal and a ✓ once rated.
- `ScoreCard`: 3 role buttons (horizontal), 5 criterion rows with buttons 1–5 at least 44 px, optional note textarea, `حفظ تقييم الزيارة` ⇒ `enqueue({kind:'rating'})`. Shows the plan goal for this pharmacy and `had_order` when known. Save disabled until a role and all 5 scores are chosen.
- `إنهاء الجولة وإصدار التقرير` ⇒ route-time 1–5 ⇒ `SessionSummary`: overall % badge, arrow vs `last_month_pct`, top/lowest criterion with averages, pick exactly 2 strengths + 1 development area + note ⇒ `إرسال التقرير للمندوب`. Block end while `pending()` is non-empty («يوجد تقييمات لم تُرسل بعد — تأكد من الاتصال»).
- Admin only: a «إعدادات القوائم» section on the home view to edit the four option lists (`PUT /options`).
- [ ] **Step 1:** Implement.
- [ ] **Step 2:** Typecheck (filtered).
- [ ] **Step 3:** Browser test on preview `alpha-group-frontend-local` (5174) against the coaching harness as `mgr`: start session for rep 2, see brief with the overdue pharmacy first; scanner opens (camera permission prompt is acceptable in the pane; for the scan itself, call the decode handler with a payload built by `buildQrPayload` via `javascript_tool`); score card saves; set network offline (DevTools not available ⇒ stop the harness), rate, restart harness, confirm the queue flushes; end + send. Screenshot each screen at mobile width.
- [ ] **Step 4: Commit** `feat(coaching): manager screens`.

### Task 7: Rep banner, check-in QR, report and sign-off; notification bell

**Files:**
- Create: `src/components/coaching/DoubleVisitBanner.tsx` (polls `/mine/active` on mount and every 60 s; thin gold bar «وضع الزيارة المزدوجة نشط — مع [المدير]» + button `Check-in مع المدير`), `src/components/coaching/RepCheckinQr.tsx` (pick pharmacy — plan first, then search; generate `visit_uuid` via `crypto.randomUUID()`; post check-in through the queue-free API with GPS from `utils/geolocation.ts`, retrying silently; full-screen QR from `utils/qr.ts`, regenerated each 30 s window; poll `/visits/{uuid}/status` every 3 s; close with «تم بدء الزيارة مع المدير» when joined), `src/components/coaching/RepReport.tsx` (scores per criterion, 2 strengths, development area + note, comment box, `تأكيد الاطلاع والبدء بالتنفيذ`; read-only after sign)
- Modify: `src/layouts/Layout.tsx` (render `DoubleVisitBanner` for role `rep` only), `src/components/NotificationBell.tsx` (merge `/coaching/notifications` items; clicking opens `/coaching?session=<id>`), `src/pages/CoachingPage.tsx` (rep view = their sessions + `RepReport`)
- [ ] **Step 1:** Implement. When `buildQrPayload` throws, show its Arabic message instead of the QR.
- [ ] **Step 2:** Typecheck (filtered).
- [ ] **Step 3:** Browser test as `repa` with the session from Task 6 active: banner visible; as rep on a day without a session (end the session first) banner absent and the pharmacy-visits page unchanged; QR renders and changes after 30 s; manager join (via API in a second tab or script) closes the QR screen; bell shows «بدأ المدير … جولة زيارة مزدوجة معك اليوم» and later «تقرير الزيارة المزدوجة وخطة التطوير جاهزة للاطلاع»; sign ⇒ read-only. Screenshots at mobile width.
- [ ] **Step 4: Commit** `feat(coaching): rep banner, check-in QR, report sign-off`.

### Task 8: Whole-feature check and handoff

- [ ] Re-run `coaching_unit_test.py` and `coaching_api_test.py` from a fresh harness DB: all pass.
- [ ] Full typecheck of changed frontend files; `npm run build` succeeds.
- [ ] `git status` in both repos: `tools/phenix_sync/*` untouched by these commits.
- [ ] Report to the user in Arabic with screenshots, marked «غير مرفوع». On «ثبّت»: push both repos, check GitHub deployment statuses, probe `/api/v1/coaching/options` (expect 401 without token) and the live bundle for «الزيارة المزدوجة», then run `POST /api/v1/migrate/seed-permissions` only with the user's consent (it writes permission rows to production).
- [ ] Remind the user about phase 2 (executive dashboard) once phase 1 is live.
