# Rep leave + company holidays — design

Owner brief 2026-12-29: a rep asks for leave in the app, his manager approves or rejects, and approved
days never count against him in the call plan, the adherence or the reports. Added by the owner: company
holidays (Eid, an occasion) for everyone, on the same page.
Approved by the owner: approach 1 (leave is its own record, checked everywhere); leave for coming days
only; everything sits in the permissions matrix, ON by default (reps may ask, managers/admin approve) and
adjustable from the Permissions page.

## Why
A rep on leave today shows missed calls and low adherence in the plan, the scorecard (PIP input), the
campaigns and the reports. Leave must take those days out of what is required, and his customers
(visits, collection appointments) must not fall through.

## Goals
1. Leave request: rep, from, to, kind (اعتيادية / مرضية / طارئة / غيرها), optional reason, status
   (بالانتظار / موافق / مرفوض / ملغي), who decided, when, manager note.
2. Rep: «طلب إجازة» → dates + kind (+ reason); his requests with their status; cancel while pending.
   Refused: overlapping an approved or pending request of his; a start before today; today when he
   already logged a visit today; end before start; longer than 30 days.
3. Manager: pending requests of HIS reps only (admin: everyone) with rep, dates, working days, and what is
   planned in those days (plan calls, collection appointments + amount owed). Approve (with the
   coverage choice, §6) / reject, both with an optional note.
4. Notifications (the existing bell, order_events): new request → the rep's managers (fallback: admins);
   decision → the rep.
5. After approval:
   - the plan day shows «إجازة» (no daily target, Auto-Fill and «إضافة» refused, existing rows greyed);
   - adherence, the scorecard's working days and the reports leave those days out;
   - saving a pharmacy visit / doctor visit / doctor call on a leave day is refused («أنت بإجازة اليوم»).
6. Customers of the leave days — the manager chooses per request:
   - postpone: plan rows already on a leave day move to the matching working day after the return (1st
     leave day → 1st working day back, 2nd → 2nd …, existing postpone mechanism: status postponed +
     postponed_to + a new row there); the rep's collection appointments falling in the leave move to
     the first working day back;
   - transfer to another rep of the same plan kind (sales / medical; manager: from his team, admin: any): plan rows already on
     those days are added to his plan the same day (reason kept, tag leave_cover; skipped if already
     there) and the original rows are marked skipped with a note; the collection appointments become
     his (same date) — his Auto-Fill takes them (own_appointments_on) and the Collections page shows
     them under him.
7. Calendar (same page): a month grid, per day who is on leave (approved; pending dimmed) and holidays.
   Manager: his team; admin: everyone.
8. Company holidays (same page): add a day (or range) with a name, remove (soft delete). A holiday is
   like Friday for everyone: no daily target, not a working day for the scorecard / doctor KPIs / the
   «next working day» of tasks, not counted in leave days. Visits stay allowed (a rep who works adds
   his calls, as on a Friday); appointments on a holiday do not move by themselves.

## Non-goals (v1)
Leave balances / annual entitlement; past days (sick leave after the fact); cancelling an approved leave
(admin can reject only while pending); half days; leave for office roles; moving appointments that
another rep set at the same pharmacy.

## Storage (new tables only, created on first use; no ALTER of existing tables; old data untouched)
- `leave_requests`: id, representative_id, rep_user_id, start_date, end_date (Date), kind, reason,
  status (pending|approved|rejected|canceled), coverage (postpone|transfer|null), cover_rep_id,
  requested_at, decided_by, decided_by_name, decided_at, manager_note, canceled_at.
- `company_holidays`: id, day (Date), name, created_by, created_at, deleted_at, deleted_by.
- `appointment_moves`: id, log_id, original_date (the appointment as stored: (log_id, date) identifies
  one, collection_appointments row or the legacy activity_logs.collection_date), new_date, new_user_id,
  leave_id, created_at. The latest row per (log_id, original_date) wins; applied inside
  routers/collections._resolve_appointments so every reader (Collections page, plan, reports) sees the
  moved date / owner.
- `leave_plan_moves`: id, leave_id, item_id (cycle_day_items), action (postponed|transferred),
  new_item_id, created_at — what the approval did, for the record.

## Permissions (services/feature_permissions.FEATURES; matrix rows, can_edit counts)
- `leaves_request` — roles rep, scientific (default ON for them).
- `leaves_approve` — roles admin, manager. A manager acts on his team only (get_customer_scope rep_ids);
  nobody decides his own request (a manager's leave goes to the admin).
- `holidays_manage` — role admin.
The page /leaves opens for anyone holding one of the three; each tab shows by its permission.

## One rule, one helper (services/leave_days.py)
`off_days(db, rep_id, first, last) -> {date: "leave"|"holiday"|"friday"}` and
`on_leave(db, rep_id, day) -> Optional[LeaveRequests]` (approved only). Used by: routers/cycle_day
(day view, autofill, add item), services/cycle_day.month_adherence (rows on leave/holiday days dropped),
services/rep_scorecard.working_days + services/doctor_kpis.working_days (subtract), routers/reports
next-working-day, routers/activity_logs (pharmacy-visit, doctor-visit, generic/batch visit types),
routers/doctor_calls (save/submit).

## Approaches considered
1. (chosen) Leave as its own record + one helper everywhere — one source of truth; a plan built after
   the approval still knows; cost: ~6 call sites.
2. Write the leave into the plan (day/rows marked leave) — changes existing tables; plans built later
   don't know; still needs (1)'s check.
3. Only move/delete rows on approval — simplest, but working days and visit blocking still need a record.

## Tests (local harness, sqlite + HTTP)
Rep asks → manager sees it with planned calls/appointments → approves (postpone) → plan day «إجازة»,
Auto-Fill refused, visit refused, rows/appointments moved, adherence excludes; second request with
transfer → the cover rep's plan + Auto-Fill get them; reject; cancel; overlap refused; manager of
another team refused; holiday: no target, excluded from working days, visits allowed. Bell events for
both sides. Existing tests (cycle plan, visit outcomes, pytest) stay green.

## Calls made by Claude (owner to check)
- Leave may start today only if the rep logged no visit today; max 30 days; Fridays and holidays are
  not counted as leave days.
- A request may not overlap another pending or approved request of the same rep.
- Cancelling an approved leave is out of v1.
- Holidays do not block visits and do not move appointments (like Friday).

## Left to the builder
Exact screen layout (follow the app's cards and Arabic labels); the nav entry (sidebar «الإجازات»
plus a «طلب إجازة» button on the rep's plan page); message wording.
