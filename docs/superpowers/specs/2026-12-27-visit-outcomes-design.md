# Visit outcomes (pharmacy visit) — design

Owner brief 2026-12-27: a rep's pharmacy visit must say *why* nothing was sold, not only how much.
Approved by the owner: approach A (the outcome replaces «حالة الزيارة» on new visits), radius 100 m.

## Goals
1. Outcome (required, one tap): order / collection / order+collection / payment promise / refused /
   owner absent / follow-up only. Free note stays optional.
2. No order (every outcome without an order): reason required — stock enough / price / competitor /
   old debts / not interested / other (+ text).
3. Competitor: product name and price, optional.
4. Collection: «كامل / جزئي». Partial or payment promise: date and promised amount required, saved as a
   collection appointment of the customer (shows in the daily plan) with its amount.
5. Start (pharmacy chosen: time + GPS) and end (save: time + GPS, as today). Distance to the confirmed
   pharmacy location and duration are stored. Suspicious = farther than the radius (company setting
   gps_radius_m → 100 m) or shorter than 2 minutes. Never blocks saving.
6. Pharmacy not in the rep's plan for today: reason required — customer asked / collection / on my way /
   other (+ text).
7. Cash handover: accounting/manager (debts_handover permission) may give the handover date (≤ today;
   default now) with the receipt number that exists. New report: per rep, cash not handed over for > 3 days.
8. Reports page tab «نتائج الزيارات»: outcome mix per rep, top no-order reasons (+ competitors),
   promise keeping (kept / partial / missed / not due), suspicious visits.

## Non-goals
Doctor visits; editing old visits; offline queue for pharmacy visits.

## Storage (no ALTER of existing tables; created on first use / at startup)
- `visit_outcomes` (log_id unique, outcome, no_order_reason, no_order_note, competitor_product,
  competitor_price, collection_kind, unplanned_reason, unplanned_note, started_at, start_lat, start_lng,
  ended_at, duration_s, distance_m, suspicious, suspicious_reasons, created_at).
- `appointment_amounts` (appointment_id unique → collection_appointments.id, amount).
- Old visits have no row: every report reads them as «غير مسجّل».

## Mapping to the old visit_type (old readers keep working)
order, order_collection → new_order; collection, payment_promise → debt_follow_up;
follow_up, refused, owner_absent → follow_up.
The «طلبية» redirect to the order page keeps working (draft carries the new fields).
Promise appointments reuse DebtAppointmentsField (date + invoices) with an amount per appointment.

## Promise keeping
kept = payments of that customer from the visit day to the date (inclusive) ≥ amount; partial = some;
missed = none and the date passed; not due = date not reached.

## Calls made while building (2026-12-27)
- Unplanned reason is asked only when the rep has a plan that day; a rep with no plan today is not asked.
- Full collection asks for no appointment; only partial / payment promise ask date + amount.
- «طلبية» / «طلبية واستحصال» still open the order page (as «طلبية جديدة» did); the form comes back with the outcome.
- Promise kept = payments made after the visit up to the end of the promised day (Baghdad) ≥ amount.
- «short» shows in «تحقق الزيارات» (new column) but is not scored by the scorecard's GPS item.
- Handover date: confirmed_at stays the real confirmation time; handed_over_at takes the given day (noon, Baghdad).
- Radius 100 m = code default (nothing stored on prod); a rep/company value set in the scorecard settings still wins.
