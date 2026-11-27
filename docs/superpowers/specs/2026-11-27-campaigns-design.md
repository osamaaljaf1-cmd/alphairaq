# Campaigns (Sales Gamification) — design

Date: 2026-11-27. Agreed with the owner in conversation (Arabic); "your call" marks decisions the
builder made and the owner can still change.

## Why

Raise the reps' drive through competition instead of direct managerial pressure, without rewarding
the wrong things (credit sales nobody collects, stuffing warehouses, duplicate customers). Four reps
pilot it now; the whole team (Baghdad + provinces) joins later, so everything scales by league/team.

## Goals / non-goals / anti-goals

- Goals: a managers' page to launch and follow campaigns; each rep sees the running campaigns, his own
  progress bar, the top three of his league, his team, and his badges.
- Non-goals (later): doctors (medical reps' stages Unaware -> Trialist), paying prizes (the app shows
  the prize text only), a per-territory difficulty multiplier.
- Anti-goals: a rep can lift his score by delaying collections, loading a warehouse that does not sell,
  adding a pharmacy twice, or selling on credit without collecting.

## Decisions (owner)

- Campaign types: **item** (units of chosen products), **collection** (money collected), **quota**
  (packages: a strong + a weak product together, the weak one at a minimum quantity, with bonus /
  gift). Each has a start and end date and a prize text.
- Visibility: the campaign is visible to all; the ranking shows **the top three**; each rep sees how
  far he got.
- Fairness: ranking by **% of the rep's own goal** (the goal is sized to his territory).
- A quota package is complete within **one order**; the rep picks the package in the order screen
  (it fills the lines with the minimum quantities and the bonus / gift).
- Provincial reps sell to warehouses: they are measured on **what left the warehouse** (sell-out from
  stock counts + our invoices) and on re-orders, not on what was loaded into it.
- Badges and team challenges are in this phase; the Cycle Plan counts as enabled for badges.

## Design

### Leagues and teams
- Each rep has a league: `baghdad` (default) or `province`. Rankings are per league (top three per
  league). Your call: set on the campaigns page by the manager.
- Teams (any grouping: Karkh vs Rusafa, Baghdad vs provinces): a team's score in a campaign is the
  **average %** of its members (fair to unequal team sizes).

### Campaign
- Fields: name, kind, start/end (Baghdad dates, inclusive), prize text, league (`all` / `baghdad` /
  `province`), products (item kind), package (quota kind: lines {product, min qty, gift qty, bonus %}),
  gatekeeper `min_collection_pct` (item and quota kinds; default 80, empty = off), status `active`
  until the manager approves the results (`final`, winners frozen).
- Goals: one per rep. The app suggests, the manager edits before or during the campaign:
  - item: the rep's monthly target qty of those products (Target page) x campaign days / month days;
    without a target, his daily average of the last 60 days x days x 1.2 (your call: +20%); min 1.
  - collection: his daily average collected over the last 60 days x days x 1.2.
  - quota: his monthly target qty of the weak product x days / month days / its minimum; else 5.

### Progress (what counts)
- item, Baghdad reps: units of the campaign products in his printed orders (the app's sale rule:
  printed date, Baghdad) within the window.
- item, provincial reps: per warehouse of his areas and product, units out = count near the start +
  our deliveries between - count near the end (counts from the visit's shelf count). Without two
  counts the warehouse shows "needs a count"; the rep is reminded to count at the start and the end.
- collection: net received of his non-cancelled payments within the window. Your call: every
  collected dinar counts the same (no extra points for old debts, so nothing rewards delaying);
  on-time collections (on/before the agreed appointment) are shown beside it.
- quota: his printed orders in the window that hold every package product at its minimum = one
  package each; the weak product's units in those orders are shown beside it. Detection is from the
  order lines, so an order made without the picker still counts.
- Gatekeeper (item, quota): collected / sold (his payments vs his printed sales in the window) must be
  >= the campaign's %; below it the rep is shown as "locked" and left out of the top three.

### Side awards (per campaign)
- Best improvement: progress vs the same number of days just before the start.
- Most new pharmacies: pharmacies whose first printed order ever falls in the window, by the rep; the
  manager can reject one (duplicate / not new).

### Badges (per month, computed)
- Sniper: Cycle Plan adherence >= 95% in two consecutive weeks.
- Retention hero: >= 3 pharmacies that were AR at the start of the month placed >= 2 printed orders.
- Full coverage: every tier-A account of his areas visited this month.

### Screens
- `/campaigns`, permission page `campaigns` (seeded admin-only; the owner enables roles himself).
  - Manager/admin: campaigns list (running / ended), new campaign form (products or package, goals
    table with suggestions to edit), full ranking per league with locks and side awards, teams and
    leagues management, approve results.
  - Rep: running campaigns of his league, his bar and %, top three, his team's place, his badges.
- Orders: a "باقة كوتا" button lists the packages of running quota campaigns; choosing one adds its
  lines (min qty, gift, bonus); quantities stay editable.
- Bell: campaign started (first two days), ends tomorrow, results approved.

### Data
New tables only (create_all): `campaigns`, `campaign_products`, `campaign_package_lines`,
`campaign_goals`, `campaign_rejections`, `campaign_results`, `rep_leagues`, `teams`, `team_members`.

## Left to the builder
Layout and copy of the screens, exact query shapes, caching.

## Revision 2026-11-28: quota by gift value (owner)

Replaces the "package of a weak + a strong product" quota above.
- Each quota product has a **bonus %** (free pieces, e.g. 10% = 10+1; the campaign sets one % for all,
  a product may set its own) and a **gift value per piece** (IQD).
- **Essential** products carry a minimum quantity and must be in the order at it; non-essential ones
  are at the customer's choice.
- The campaign has a **prize value**. Gift = sum of sold qty x gift value (bonus pieces not counted);
  each prize value of gift is one quota (400,000 on a 200,000 campaign = 2 quotas).
- Several quota campaigns may run together; the customer chooses one per order in the order screen
  (stored in `campaign_order_picks`). Only orders pinned to the campaign count, printed in the window.
- The order screen adds the essentials at their minimum with their bonus, shows the gift total against
  the prize, and says what to add (to the next quota or to a bigger prize) or that it is over.
- Builder calls: one essential minimum covers every quota of the order; the campaign of an order is
  fixed once it is printed; a rep changes it on his own pending order only (the order edit rules).
