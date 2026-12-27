# 0014 — Money integrity: one eligibility function, single-use offers, ledger that cannot be deleted

* **Status:** Accepted
* **Date:** 2026-10-18, extended 2026-12-23 (late purchases, outbox — migration 012)
* **Fixes:** B45, B24, B23, B22, B25, B21, B26, B38, B39 (`docs/AUDIT.md`), stage C

## Context

The audit found that the system paid cashback by rules that existed in
several places at once, and none of them was complete:

* **B45** — transaction_listener logged a failed accrual and committed the
  Kafka offset anyway (a Postgres restart lost the cashback for good). An
  accepted offer was "single use" only because the listener deleted its
  Redis key after the commit: a crash between the two, or the duplicate
  branch (which never deleted the key), let the offer pay for every purchase
  until the key's TTL (up to 7 days). The consumer group started at
  `latest`, the transaction time was ignored, one malformed notification
  stopped both consumers.
* **B26 / B21 / B25 / B22** — rec_api offered and the listener paid without
  looking at target segments, consent, RFM range, per-category minimums, the
  campaign's date window or its daily limit. Only the unused
  `/campaigns/applicable` checked targeting, and it took *any* old GRANTED
  consent, ignoring a later revocation. The daily-limit "auto-pause" queried
  a ClickHouse table that does not exist.
* **B24** — deleting a PAUSED / COMPLETED campaign cascaded into
  `cashback_accruals`: the ledger of what the bank owes its customers.
* **B23** — `POST /campaigns/{id}/budget/check` debited `budget_spent` for
  a "reservation" nobody ever consumed or released.
* **B38** — status changes were read-then-write: an `activate` racing the
  scheduler's `complete` revived a COMPLETED campaign.
* **B39** — the ML-limits kill switch failed open: a failed Redis publish
  was swallowed, `PUT /ml-limits` answered 200, and the periodic republish
  was the last step of a shared try that any earlier failure skipped.

## Alternatives

| Option | Pros | Cons |
|--------|------|------|
| Fix each check where it lives (rec_api SQL, listener SQL, `/applicable`) | Smallest diffs | Three copies of the same rules — exactly how they drifted apart |
| A shared Python library imported by the services | One codebase | Services have separate dependency sets and deploys; the SQL still differs per caller; the database cannot enforce it |
| Event-sourced ledger / separate payments service | Strongest audit trail | Far beyond a thesis demo; another service on the money path |
| **Rules as SQL in Postgres (`eligible_campaigns`, `calculate_cashback`), money only inside one PG transaction with row locks, constraints and a trigger as the last line of defence (chosen)** | One definition every caller uses; the database rejects what code gets wrong; testable directly in SQL | Business rules in PL/pgSQL / SQL; a migration per rule change |

For the budget "reservation" (B23): a reservation table with idempotency
keys, expiry and confirm/release was considered and rejected — nothing
consumes reservations. The accrual transaction is the only place that spends
budget, under the campaign row lock.

## Decision

### One definition of "who gets which campaign" (B26, B21, B25, B22)

Migration 009 adds `eligible_campaigns(p_user_id, p_mcc, p_amount, p_at)` —
a `STABLE` SQL function, the **only** eligibility definition. Offers (rec_api,
mobile_api, `GET /campaigns/applicable/{user_id}`, `p_amount = NULL`) call
`offerable_campaigns`, which is the same rows minus the campaigns down to their
budget reserve (below). The accrual calls `payable_campaigns` with the purchase
amount and `transaction_date`: the same conditions minus whom the campaign targets
(migration 037, below). No caller adds conditions of its own. A campaign is
eligible when all hold:

* `status = 'ACTIVE'` and `archived_at IS NULL`;
* `start_date <= p_at < end_date`;
* the MCC is one of the campaign's categories, and the amount (if known) is
  at least `COALESCE(category minimum, campaign minimum, 0)`;
* the user's segment is targeted (an empty target list targets everyone);
* the **latest** `personalised_cashback` consent (by `created_at`, then
  `consent_id`) is GRANTED — no consent row, no campaign;
* the user is not in the campaign's control group (migration 028:
  `in_campaign_control`, a hash of the user and the campaign);
* with `rfm_min` / `rfm_max` set, `users.rfm_score` is known and in range
  (fail-closed: an unknown score is not eligible);
* budget left > 0, and with a `daily_limit`, `spent_today < daily_limit`,
  where `spent_today` sums the campaign's accruals for purchases made on the
  same Moscow day as `p_at` (migration 016). A purchase stamped in the future
  counts on the day it is booked, both as `p_at` and in the ledger
  (`LEAST(transaction_at, accrued_at)`), so it cannot get round today's limit;
* with a `max_cashback_per_month`, the customer has some of it left for the
  Moscow month of `p_at` (migration 029: `client_cashback_left`, the same
  `LEAST(transaction_at, accrued_at)`).

Rows are ordered by `cashback_rate DESC, start_date DESC, campaign_id`;
rec_api takes the first row per candidate MCC (a candidate without an
eligible campaign is dropped before the BRE). The function is a single SQL
statement, so the planner inlines it into the caller when its arguments are
parameters or columns (rec_api: `LATERAL` over `unnest(:mccs)`); a consent
index `(user_id, consent_type, created_at DESC, consent_id DESC)` makes the
latest-consent lookup one index probe.

`calculate_cashback(campaign, mcc, amount)` replaces the 2-argument version
(dropped, no wrapper: a call without the MCC cannot apply the category
minimum): 0 for an MCC outside the campaign's categories or an amount below
the effective minimum; the `rate_tiers` scale is unchanged. Since migration 029
it is also cut to `max_cashback_per_purchase`, and
`purchase_cashback(campaign, user, mcc, amount, at)` cuts the result to what is
left of the customer's `max_cashback_per_month`. Both caps are optional, and
unlike the daily limit they reduce the payment instead of refusing it: the
customer made the purchase knowing the cap, while the daily limit is the bank's.
The monthly sum cannot be overrun by parallel purchases, because they take turns
on the campaign row lock of step 2.

`users.rfm_score` (SMALLINT 1…5, 5 = best, NULL = unknown) is filled by the
demo seeder now — the quintile of R + F + M quintiles over
`user_rfm_features` — and by the ETL later.

### Single-use offers and the accrual transaction (B45, B22)

The offer payload mobile_api writes on accept is
`{"campaign_id","recommendation_id","accepted_at","activation_id"}`; a key
without `recommendation_id` (written before stage C) is never paid
(`legacy_offer`). `AccrualEngine.accrue(...)` runs one Postgres transaction:

1. `recommendations … FOR UPDATE` — the offer must exist and belong to
   (user, campaign, MCC) (`offer_mismatch`); an accrual of this offer, or of
   this purchase under any offer (or a pre-009 row without one), is a
   `duplicate` — only in the first case is the offer consumed (its key
   released), a newer offer met by a replay keeps its key; otherwise it must
   be ACCEPTED (`offer_not_accepted`) no later than the purchase
   (`accepted_after_purchase`: `responded_at`, truncated to whole seconds —
   the precision producers stamp `transaction_date` with — `<=
   transaction_at`; an unknown `responded_at` is not paid; the key stays for
   a later purchase) and `expires_at > transaction_at` (`offer_expired`);
2. `cashback_campaigns … FOR NO KEY UPDATE` — serialises budget and daily
   limit with other accruals and status changes, without blocking the FK
   check (`FOR KEY SHARE`) of offers rec_api / mobile_api write for the
   campaign;
3. the campaign must be in `payable_campaigns(user, mcc, amount,
   transaction_at)` (`not_eligible`);
4. `purchase_cashback(...)`; 0 → `zero_cashback`;
5. the bank's own limits allow no partial payouts: `spent_today + cashback >
   daily_limit` → `daily_limit_reached`, `cashback > budget left` →
   `budget_exhausted`;
6. `INSERT … ON CONFLICT DO NOTHING` with the `recommendation_id`: the
   unique keys `(transaction_id, campaign_id)`, `recommendation_id` and
   `transaction_id` of rows with an offer (`uq_accrual_transaction`;
   migration 009, NULL allowed for legacy rows) all mean `duplicate` and
   leave the budget alone — two consumers replaying one purchase under two
   offers pay it once; otherwise `budget_spent += cashback`. COMMIT.

After the commit (best effort — the ledger is already right): a Lua
compare-and-delete removes the Redis key only while it still holds *this*
`recommendation_id` (mobile_api may have written a newer offer), also after a
duplicate of the same offer, so a lost `DEL` is repaired by the next
purchase. The `cashback.accrued` event (with `recommendation_id` and
`transaction_at`) is written in the same transaction and published by the
outbox relay (below). The daily limit is enforced here and in eligibility; there
is no status flip, so nothing has to "resume" a campaign the next day
(`auto_pause` stays as a column and means "stop paying for the rest of the
day" (Moscow time), which is now always the behaviour; the campaign wizard
shows that as a note instead of a switch).

Metric `accrual_engine_total{outcome}`: `success`, `offer_mismatch` (also an
unknown `recommendation_id`), `offer_not_accepted`,
`accepted_after_purchase`, `offer_expired`, `not_eligible`, `zero_cashback`,
`daily_limit_reached`, `budget_exhausted`, `duplicate`; listener outcomes add
`no_offer`, `legacy_offer`, `bad_offer`, `dead_lettered`.

### Refusals are kept (migration 030)

Support has to tell a customer why a purchase brought no cashback, and the
reason used to live only in the service log. The listener writes every refused
purchase to `accrual_refusals`: the outcome above and, for `not_eligible`, which
conditions failed (`payable_refusals(...)`: `campaign_refusals`, the twelve
conditions of `eligible_campaigns`, minus the targeting that is not asked; tests
keep both equal to their functions). `GET /customers/card` shows them next to the
offers and accruals.

* **Not stored:** `no_offer` — that is nearly every purchase of the bank — and
  `duplicate`, which is already paid.
* **The first reason stays** (`ON CONFLICT DO NOTHING`): a replay a week later may
  find the campaign paused, which explains nothing.
* **A separate transaction after the decision.** The table is an explanation, not
  a part of the ledger. If the write fails, the message is retried like any other
  failure; the decision is repeated and stays a refusal or pays.
* **No foreign keys:** a purchase must not be dead-lettered because its
  explanation refers to something that is gone.

### Late purchases (migration 012)

A purchase made in time must be paid however late it is processed (consumer
lag, a Postgres or Kafka outage). Before 012 three things denied it: the Redis
key expired with the offer (`no_offer`), the next accepted offer had taken the
key over (`accepted_after_purchase`), or campaign_manager had completed the
campaign after its `end_date` (`not_eligible`).

* **Offer lookup in Postgres.** `AccrualEngine.find_offer(user, mcc, at)`
  returns the latest ACCEPTED offer that covered the purchase time (partial
  index `ix_recommendations_accepted`). The listener asks for it when there is
  no key and the purchase is at least `LATE_PURCHASE_AFTER_S` (60 s) old, or
  when the key holds an offer accepted after the purchase. `accrue()` then
  applies every rule as usual, so the lookup cannot pay anything twice.
* **The hot path stays one Redis read.** Most purchases have no offer; asking
  Postgres about each of them would defeat the key. For purchases younger
  than 60 s mobile_api keeps the key `ACCEPTED_OFFER_GRACE_S` (600 s) after
  the offer expires — this must stay above `LATE_PURCHASE_AFTER_S`. The grace
  does not prolong the offer: `expires_at` is compared with the purchase time.
* **A campaign that ran to its end.** Trigger `trg_campaign_active_until`
  stamps `cashback_campaigns.active_until` on ACTIVE → COMPLETED.
  `payable_campaigns` accepts a COMPLETED campaign when
  `active_until >= end_date`; the date window still applies, so nothing
  changes for `p_at = now()` (offers, `/applicable`). A campaign completed
  early, expired while PAUSED, archived, or completed before 012 pays nobody,
  as before.
* Catching up after a lag costs one indexed Postgres read per purchase without
  a key; the consumer returns to one Redis read once it is less than 60 s
  behind.
* Consent and budget are judged as of processing, as before: only the offer,
  the campaign's status and its dates are judged as of the purchase.
* Metric `transaction_listener_offer_lookups_total{result}`; log
  `late_purchase` with the outcome.

### Outbox for `cashback.accrued` (migration 012)

The accrual transaction also inserts the event into `event_outbox`:
both commit or neither does. `app.outbox.OutboxRelay`, a third supervised
loop of transaction_listener, takes the oldest rows `FOR UPDATE SKIP LOCKED`,
publishes them with `acks=all`, deletes the acknowledged ones and commits. The
engine wakes it after every accrual; a 5 s poll picks up what a crashed
replica left.

* Delivery is **at least once**: a crash between Kafka's acknowledgement and
  the commit repeats the event. Consumers deduplicate by `accrual_id`
  (campaign_manager's SSE bridge remembers the last 10 000).
* Order is oldest first, not guaranteed across replicas; each event stands on
  its own.
* With Kafka down accruals continue and the queue grows: gauges
  `outbox_pending_events`, `outbox_oldest_event_age_seconds`, alert
  `OutboxStuck` (> 5 min).
* The service no longer needs Kafka to start: every Kafka client belongs to a
  supervised loop.

A debezium-style CDC connector was rejected (another service to run for one
topic), and so was a `published_at` column on the ledger: it would make the
ledger mutable and lacks `transaction_at`.

### Kafka delivery: retry, seek, DLQ (B45)

* `transaction_at` is the Avro `transaction_date` (aware UTC; naive = UTC).
  `transaction_id`, `user_id`, `mcc_code`, `amount` (numeric, finite) and
  `transaction_date` are required.
* **Permanent** errors — `PermanentMessageError` (undecodable Avro by the
  same rules as the ETL consumer, a non-record, missing / invalid fields, a
  purchase dated more than `FUTURE_PURCHASE_TOLERANCE_S` (300) ahead),
  Postgres SQLSTATE classes 22 (data) and 23 (integrity), Redis `WRONGTYPE`
  — publish the raw key / value / headers to `transactions.accrual.dlq`
  (created on demand, `DLQ_REPLICATION_FACTOR`; the listener's own `acks=all`
  producer) with headers `dlq.error`, `dlq.source.topic`,
  `dlq.source.partition`, `dlq.source.offset`, `dlq.consumer.group`, and
  the offset is committed past the message. The topic is created with
  `retention.ms=-1`: it holds the only copy of the purchase, and the broker's
  default would erase it after 7 days.
* **Replay** — `python -m app.dlq list | replay | close` in
  transaction_listener. A dead letter goes through the listener's own code
  again, under the same rules and locks. A record cannot be removed from the
  middle of a topic, so what has been dealt with is remembered in
  `dead_letters_closed` (migration 014). Republishing to `transactions.raw`
  was rejected: the operator would not see the outcome, and a message that is
  bad in itself would come back to the DLQ as a new one.
* **A purchase dated in the future is set aside, not paid.** Its month decides
  when the cashback is paid out and its time which offer covers it, so a date
  years ahead would never be paid out. The tolerance of 5 minutes is the one of
  the ETL validator. Clamping the date to now was rejected: a purchase of three
  hours ahead is most likely local time sent without an offset, and guessing
  could pay it by the wrong offer. Once its time has come, a replay processes it
  as usual.
* **An outage is retried for as long as it lasts** (connection, timeout,
  deadlock, serialisation, an undefined function during a deploy, a failed
  DLQ publish): any purchase would fail now. The failed partition is sought
  back to the failed offset, every later partition of the batch to its first
  record, the done prefix is committed, and the batch is re-read after a
  backoff of 1 s doubling to 30 s (`RETRY_BACKOFF_INITIAL_S` / `_MAX_S`). A
  replay is safe: a purchase that was paid — under any offer — ends in
  `duplicate`, and an offer accepted after the purchase does not pay it.
* **Anything else is unexpected** — a bug that one purchase runs into, a
  `RAISE` in a trigger. It is tried `UNEXPECTED_ERROR_ATTEMPTS` times (5, 15 s
  in all) with the same backoff, and only its partition is paused meanwhile.
  Then it goes to the DLQ like a permanent failure, with a note in
  `dlq.error` and the traceback in the log. Retrying forever was the first
  design: safe for that purchase, but every purchase behind it in the
  partition waited too. The DLQ keeps it just as safe, raises an alert and
  replays it. More attempts were rejected: a bug that hits one purchase in a
  hundred would hold the partition longer than it takes the next one to come.
  The list of outages is explicit (`is_outage`); a separate parking topic
  was not needed. Attempts are counted in memory: a restart starts them over.
* `auto_offset_reset='earliest'` for the accrual group; a failed commit
  (rebalance) is logged and the loop goes on. The notification consumer
  skips malformed messages; both loops run under a supervisor that restarts
  a crashed loop with a 1 → 30 s backoff.

### The ledger is never deleted; archive instead (B24)

* Foreign keys from `cashback_accruals` and `recommendations` to campaigns
  are `ON DELETE RESTRICT`; `campaign_categories` stays `CASCADE`.
* `DELETE /campaigns/{id}` → 204 only for a DRAFT without recommendations
  and accruals; anything else → 409 `campaign has history — archive it
  instead` (the foreign-key violation maps to the same 409).
* `POST /campaigns/{id}/archive` (permission `campaigns_delete`) sets
  `archived_at` for PAUSED or COMPLETED campaigns (ACTIVE → 409 "pause or
  complete the campaign first", DRAFT → delete it). Lists hide archived
  campaigns unless `include_archived=true`, so do the dashboard KPIs
  (`/analytics/kpis` without `campaign_id`); an archived campaign is
  eligible for nobody and its status no longer changes — neither through the
  API nor by the scheduler's `complete-expired-campaigns`.

### Status FSM in the database (B38, B25)

* Every status change is compare-and-set (`UPDATE … WHERE status =
  :expected RETURNING …`, 0 rows → 409), in the API and in the scheduler.
  The DRAFT-only edit `PATCH /campaigns/{id}` reads the row `FOR UPDATE`
  before its DRAFT check: a racing `activate` either waits for the edit or
  has committed — then the edit is a 409, not a change of a live campaign.
* Trigger `trg_campaign_status_guard` (BEFORE UPDATE OF status) allows only
  the transitions of `services/campaign_manager/app/fsm.py` — DRAFT→ACTIVE,
  ACTIVE↔PAUSED, ACTIVE/PAUSED→COMPLETED; COMPLETED is terminal. Anything
  else raises SQLSTATE 23514 with `constraint_name =
  trg_campaign_status_guard`, which the API maps to 409. `db_migrations/tests`
  derive the allowed set from `fsm.py`: changing the FSM needs a migration.
* `activate` → 409 when `now() >= end_date`; activating before `start_date`
  is allowed (`starts_in_future: true` in the response, the UI shows
  "запустится {start_date}") — eligibility starts at `start_date`.

### Two people launch a campaign (migration 032)

* A campaign spends the bank's money, and one person could set any budget and
  start it. Now `POST /campaigns/{id}/submit` hands a DRAFT over and
  `POST …/approve` (permission `campaigns_approve`) makes it ACTIVE; `activate`
  on a DRAFT is 409. `created_by` and `submitted_by` cannot approve — the role
  does not matter; `ck_campaign_two_people` holds the same in the database.
* What is launched is what was reviewed: an edit withdraws the submission, and
  approve / return carry the `submitted_at` the reviewer saw (409 if it is
  stale). The row is locked `FOR UPDATE`, so two approvals launch once.
* Pause, resume and complete need one person: a launched campaign's terms do
  not change, and stopping the spending must not wait for a colleague.
* Its budget may only grow and its end only move later, again by two people
  (migration 034). `POST …/changes` records the request in `campaign_changes`,
  another employee approves or rejects it; the new values and the decision are
  one transaction under the campaign's row lock, which accruals take as well.
  `ck_campaign_change_grows` and `ck_campaign_change_two_people` hold the rules in
  the database, a partial unique index allows one open request per campaign. The
  requester cannot approve; the campaign's author can, if somebody else asked.
  A COMPLETED campaign stays completed.
* Not covered: an administrator can create a second account and approve with it.
  The log names both (`user_created … by`, `campaign_approved … by`); preventing
  it needs accounts issued outside this system.

### The last tenth of the budget is for accepted offers (migration 033)

An accepted offer is a promise, but accruals are first come, first served: with
the budget gone before the purchase, the customer got nothing and no reason.

* `campaign_budget_reserved(total, spent)` is `spent >= total * 0.9`.
  `offerable_campaigns` drops such campaigns, so they are neither recommended nor
  accepted any more (409 `the campaign of this offer is not available now`), and
  offers not answered yet disappear. The accrual goes by `payable_campaigns` and
  spends the budget to the end.
* A share, not a reservation per offer: the size of the purchase is unknown until
  it happens, and holding `max_cashback_per_purchase` for every accepted offer
  would freeze budgets on offers most customers never use. The budget is never
  exceeded, so very large purchases can still exhaust the reserve.
* What cannot be kept is said. `GET /v1/mobile/offers` lists accepted offers that
  would not be paid now with a `problem` taken from `payable_refusals` — the
  accrual's own conditions — and `GET /v1/mobile/cashback/history` lists purchases
  from `accrual_refusals` with a `reason`. Budget, limits, consent, amount and term
  are named; segment, RFM and the control group are only "not suitable".
* An accepted offer whose campaign has no budget left no longer blocks its
  category: the customer can accept another one.
* The alert `CampaignBudgetNearlyExhausted` fires at 85 %, before offers stop.

### An accepted offer outlives the targeting (migration 037)

Segments and RFM scores are recomputed every night, and the accrual used to check
them again: a customer who had accepted an offer and left the segment since was not
paid, through no fault of their own.

* Whom to offer and whether to pay are two questions now. `payable_campaigns`
  answers the second: every condition above except the segment, the RFM range and
  the control group. Those were checked by `offerable_campaigns` when the customer
  accepted. The accrual, the nightly reconciliation and the demo seeder call it.
* `eligible_campaigns` is `payable_campaigns` where `in_target`, so nothing can be
  offered that would not be paid, and a new condition is added in one place. Both
  are inlined into the caller; serving is as fast as before.
* Everything that limits the bank's spending still holds at the purchase: budget,
  daily limit, both caps, the campaign's status and dates, the category minimum.
  So does the consent: a customer who withdrew it is not paid.
* The terms need no snapshot: the rate, tiers and categories of a launched campaign
  cannot be changed, its budget can only grow and its end can only move later.

### Budget is spent only by accruals (B23)

`POST /campaigns/{id}/budget/check` and its Redis holds are gone. Read-only
`GET /campaigns/{id}/budget` (permission `campaigns_view`) returns
`budget_total, budget_spent, remaining, daily_limit, spent_today,
remaining_today` (today = purchases since Moscow midnight, as in `eligible_campaigns`).
rec_api's R6 judges the `eligible_campaigns` row it already has (budget left,
`spent_today < daily_limit`) without a query or row lock of its own — an
offer is not money; the accrual decides.

### Upgrading a running system to 009

* **Deploy order.** 009 drops `calculate_cashback(campaign, amount)`, and the
  pre-stage-C listener logs a failed accrual and commits the offset anyway —
  every purchase it processes against 009 is lost. So: (1) roll out the new
  transaction_listener and wait until the old pods are gone — on the 008
  schema it does not accrue but retries (SQLSTATE class 42 is retryable), the
  offsets stay; (2) `alembic upgrade head`; (3) roll out campaign_manager and
  recommendation_api, which need 009. No compatibility 2-argument function
  is kept: it would let the old listener pay by the old rules (no category,
  window, consent or daily-limit checks) and write accruals without an offer.
* **Locks.** 009 rewrites hot tables in one transaction. It takes all its
  locks first, in one `LOCK TABLE cashback_accruals, recommendations,
  user_consents, cashback_campaigns, users IN ACCESS EXCLUSIVE MODE` —
  children before parents, the order the services' INSERTs lock them (row,
  then the FK parents) — under `SET LOCAL lock_timeout = '5s'`: it no longer
  holds `users` while waiting for `recommendations` (that deadlocked with an
  offer INSERT), and if it cannot get a lock it rolls back untouched instead
  of queueing everybody behind it. It still holds the locks until COMMIT
  (FK validation, indexes, the backfill — seconds per million rows): run it
  in a quiet window.
* **Legacy accruals.** Accruals written before 009 have no
  `recommendation_id`; 009 links each to the offer it paid — the latest
  ACCEPTED offer of the same user, campaign and MCC accepted no later than
  the accrual — keeping only the earliest accrual per offer and per purchase
  (the UNIQUE keys). Without the link the new engine would pay an offer
  again whose key survived the old listener's `DEL`.

### Upgrading to 012

Migrate first, then roll out transaction_listener: without `event_outbox` the
new listener does not accrue but retries (SQLSTATE class 42). The old listener
works on the 012 schema. mobile_api can go in any order; until it is updated,
a purchase made in the offer's last minute can still miss its key. Before a
downgrade stop the new listener and wait for an empty `event_outbox`: the table
is dropped with whatever is in it.

### Payout: due on the 1st of the month after the purchase (015), paid by a register (035)

Cashback is due on the 1st of the month that follows the month of the purchase.
The accrual engine stores the purchase time in `cashback_accruals.transaction_at`;
an accrual is due once its purchase is older than the start of the current month in
`CASHBACK_PAYOUT_TIMEZONE` (Europe/Moscow, the calendar the client sees).

The system has no access to the clients' accounts. Until 035 an hourly job set
`status = 'PAID'` by itself: the client was told the money had come, and nobody
had a list to transfer it by. Now an employee with the `payouts` permission does
it with a register (`payout_registers`, `payout_register_lines`):

* **Form.** Every accrual that is due becomes a line with a frozen `amount` and
  the debt `held` from it. The CSV file is one row per customer, computed from the
  lines, so it can be downloaded again and is always the same.
* **Confirm.** The bank has credited the money: the lines get `credited = true` and
  their accruals `PAID`, `paid_at = now()`. The customers the bank refused are
  listed; their lines get `credited = false`, their accruals stay PENDING and go to
  the next register.
* **Cancel.** The file was not sent: the lines are `credited = false`.
* **Once.** One OPEN register at a time (`uq_payout_register_open`), and an accrual
  is in at most one line that was not refused (`uq_payout_line_accrual`), so
  neither two employees nor a bug pay it twice or hold the same debt twice.
* **Amounts are not recomputed at confirmation:** the bank transferred what the file
  said. A purchase returned in between leaves `paid_amount > cashback_amount`, the
  usual debt.
* **The month is the purchase's,** not the accrual's: a purchase made on the 31st and
  processed on the 1st is due on that 1st. The client, though, is promised the 1st
  after the *later* of the two: the register may have gone to the bank already.
* **Eligibility is not checked again:** it decided whether to accrue, and what is
  accrued is owed. `budget_spent` does not change: it is charged at accrual.
* **Nobody forgets it silently:** `CashbackPayoutOverdue` fires when something has been
  due, or a register open, for more than three days. Customers the bank refused this
  month do not count: somebody has already decided about them.
* The client learns about it from the in-app inbox: one `cashback_paid` message
  per payout month with the total, for this month and the previous one.
  mobile_api builds it from the ledger on read instead of queueing it: a queued
  message could be lost with Redis or sent twice. It takes the month from the same
  `CASHBACK_PAYOUT_TIMEZONE`, so both services must be given the same value.

Roll out 035 before campaign_manager. The previous campaign_manager must not run next
to a new one for long: its hourly job still marks what is due as paid, past the
register. Accruals written before 015 have no `transaction_at`; `accrued_at` stands in
for it.

### Refunds (migration 021)

The source of the purchases publishes returns to `transactions.refunds`
(`refund_event.avsc`); the listener's accrual group consumes it next to
`transactions.raw`.

* **Own topic.** `transactions.raw` is also the ETL's input and the training
  data; a second record type there would have to be understood by every reader.
  The price: the two topics are not ordered relative to each other, so a refund
  may come before its purchase. It is stored in `purchase_refunds` either way, and
  `accrue()` takes it into account. An advisory lock on the transaction id
  serialises the two.
* **Always from the original.** `cashback = original × (amount − returned) /
  amount`, with `original = cashback_amount + refunded_cashback`: the roundings
  of several partial refunds do not add up. The difference leaves `budget_spent`,
  so `budget_spent = Σ cashback_amount` still holds (`BudgetLedgerMismatch`), and
  the daily limit of the day of the purchase is freed.
* **`cashback_amount` is what is due, `paid_amount` — what was paid.** They differ
  only when a purchase is returned after the payout (paid more than due) or
  when a payout is reduced by such a debt (paid less). The debt of a customer is
  `Σ (paid_amount − cashback_amount)` over the paid rows: it is derived, so
  there is no balance to get out of step with the ledger. `paid_amount` stays
  NULL for the usual payout, which is why old rows need no backfill.
* **One payout at a time.** Two registers would read the same debt and hold it
  twice; only one can be open.
* **Refused, not guessed:** a refund of another customer's purchase, a
  non-positive amount and unreadable fields go to the DLQ. More than the purchase
  counts as all of it.

* **Features count what the customer kept.** `transactions_raw` stays append-only:
  the nightly ETL copies `purchase_refunds` to ClickHouse, and the `purchases_net`
  view subtracts them. RFM scores and the model's features are computed from the
  view, so buying and returning does not make a better customer.

Not done: the offer of a returned purchase is not given back; a debt of a customer
who gets no more cashback is never collected.

Rollout: 021 → transaction_listener, campaign_manager, mobile_api, ETL. Old
versions run on the new schema and do not see refunds; the new listener without
021 retries instead of accruing.

### ML-limits kill switch fails closed (B39)

`PUT /ml-limits` commits to Postgres, then publishes the snapshot (built
from the table rows, honouring each bucket's `enabled`); a failed publish →
503 `saved but not published to the serving path; it will be retried`, and
the change stays in the database. The scheduler runs `republish-ml-limits`
every 60 s as its own job; every job (`complete-expired-campaigns`,
`export-budget-metrics`, `export-online-ctr`, `export-payouts`,
`republish-ml-limits`, …) runs in its own try and counts failures in
`scheduler_job_failures_total{task}`. A job that has not succeeded for two intervals, whatever the
reason, raises `SchedulerJobOverdue`.

### Demo data obeys the same rules

`scripts/seed_demo_data.py` writes `rfm_score` for demo users (step 4b),
seeds recommendations only for (user, campaign) pairs `offerable_campaigns`
returns now, and creates an accrual only for an ACCEPTED recommendation (its
`recommendation_id`, at most one per offer), with the purchase between
acceptance and expiry, and only if the accrual engine would pay it:
`payable_campaigns` at the purchase time, `purchase_cashback`, the daily
limit and the budget without partial payouts; `budget_spent` grows by
exactly the accrued sum. What is due goes to a confirmed register per payout
month; two customers of each were "refused by the bank", so the «Выплаты» page has
something to pay.

## Consequences

* + Offers, accruals and `/applicable` cannot disagree about the
  conditions: they run the same SQL. A rule change is one migration with its
  SQL tests (`db_migrations/tests`, in CI).
* + An accepted offer pays at most once, whatever happens to Redis or to
  Kafka redelivery; a Postgres outage delays accruals instead of losing them;
  a message that can never be processed is visible in the DLQ instead of
  silently dropped.
* + The accrual ledger survives campaign deletion attempts; a COMPLETED
  campaign cannot be revived by any code path.
* + The daily limit holds under concurrent purchases (campaign row lock).
* − Every accrual takes two row locks; all purchases of one campaign
  serialise on its row (throughput per campaign is bounded by Postgres).
* − Business rules live in SQL / PL/pgSQL; the FSM exists twice (`fsm.py`
  and the trigger), kept in sync by a test.
* − During an outage nothing is accrued (visible in
  `transaction_listener_retries_total` and the consumer lag); a purchase that
  runs into a bug waits in the DLQ for a person.
* − Downgrading 009 drops `recommendation_id`: the single-use guarantee is
  gone again on the old schema.

## Residual risks

* **`cashback.accrued` may repeat and may be late** (outbox, at least once).
  Consumers of the topic must not be the source of truth for money.
  `offer.accepted` (mobile_api) still has no outbox: it only feeds a counter
  on the dashboard.
* **A bug that looks like an outage still stalls everything.** One purchase
  that always times out, or always hits an undefined column, is
  retried forever, as during a real outage; only the metric, the lag alert
  and the logs show it.
* **The producer's clock is trusted.** `transaction_date` decides the date
  window, the offer's expiry and "accepted before the purchase" (to the
  second). Only a date more than 5 minutes ahead is refused. A purchase stamped
  within them can pass the last check; the daily limit is not affected (such a
  purchase counts on the day the accrual is booked).
* **The daily limit is per day of purchase, not per day of payment.** Late
  purchases use up the limit of their own day, so on the day they are processed
  a campaign can pay out more than one `daily_limit`. The budget still caps the
  total. Accruals made before migration 015 have no purchase time and count on
  the day they were booked.
* **The daily limit is now a hard cap for every campaign.** Before stage C
  it was never enforced (B22), and campaigns created with `auto_pause =
  false` were exempt from the intended pause. After 009 every `daily_limit`
  caps payouts, including the ones migration 006 derived from budget and
  duration for older campaigns — review those after the upgrade
  (`daily_limit = NULL` lifts the cap). The wizard no longer shows an
  "auto-pause" switch.
* **Legacy links are inferred.** The 009 backfill matches a pre-009 accrual
  to an offer by user, campaign, MCC and time. The old code's double payouts
  stay without an offer; if one of them paid a second offer whose key is
  still alive, that offer looks unpaid and pays once more (needs an old
  double payout and a surviving key).
* **Consent is "now", not "at the purchase".** The latest consent row decides,
  even if it was written after the purchase.
* **The Redis key is still the trigger for a fresh purchase.** After a lost key
  (Redis flush) the listener does not look at the ACCEPTED offer for a purchase
  younger than `LATE_PURCHASE_AFTER_S`: the customer is not paid at once. The
  nightly reconciliation finds such purchases (`unpaid_purchases`, migration
  013) and alerts; paying them is a manual decision, carried out by
  `python -m app.unpaid pay` in transaction_listener through the same
  `AccrualEngine`. It judges by the current
  campaign status and consent, so a finding may be false; it
  stays silent when the budget or the daily limit is used up by then, and it
  does not see rows the ETL quarantined until
  `python -m app.quarantine replay` (services/etl) loads them. Those raise
  their own alert (`EtlRecordsSetAside`, migration 017).
* **DLQ durability** depends on `DLQ_REPLICATION_FACTOR` (1 in the demo). A
  topic created before `retention.ms=-1` keeps the broker's default until it is
  altered (README, "Отложенные покупки").
* **Deploy order is a runbook, not enforced.** Migrating to 009 while a
  pre-stage-C listener still consumes loses those purchases (see "Upgrading
  a running system"); 009 holds its table locks until COMMIT and needs a
  quiet window.
* **Archive is one-way** (no unarchive endpoint); the demo seeder has no
  advisory lock against two concurrent runs.

## Verification

* `db_migrations/tests` — every rule of 009 with positive and negative cases,
  upgrade → downgrade → upgrade on empty and populated databases, the
  legacy-accrual backfill, the up-front locks under `lock_timeout` (CI:
  service-integration `db_migrations`).
* `services/transaction_listener/tests/integration` — single-use offers and
  purchases (a replay under another campaign's offer, concurrent replays),
  purchases before the accept, late purchases (expired key, completed
  campaign, key taken over by the next offer), the outbox through a Kafka
  outage, two relays and a crash before the commit, a purchase stamped
  tomorrow against today's limit, the campaign lock vs offer INSERTs, replay of the whole topic,
  Postgres outage mid-batch, a purchase the code always fails on, DLQ and its replay, 20 concurrent purchases against a daily
  limit (CI: service-integration `transaction_listener`).
* `services/campaign_manager/tests/integration/test_money_integrity.py` —
  delete vs archive, activate vs scheduler, DRAFT edit vs activate, budget
  endpoint, `/applicable`, archived campaigns in KPIs and the scheduler, ML
  limits with Redis down.
* `services/etl/tests/integration/test_reconcile.py` — the reconciliation on real
  ClickHouse and Postgres: only what the engine would pay, one finding per
  offer, dismissal, the settle and lookback windows, budget and daily limit.
* `services/transaction_listener/tests/integration/test_refunds.py` — partial,
  full and repeated refunds, before the purchase, after the payout, at the same
  moment as the purchase.
* `services/campaign_manager/tests/integration/test_payouts.py` — the register: what goes
  in, the file, refusals, a refund while the bank has it, the held debt, two
  employees at once, the alert. `scripts/k8s-smoke.sh` pays one on a real install.
* `services/transaction_listener/tests/integration/test_unpaid.py` — paying the
  findings: only the chosen ones, once, refusals by the engine's rules.
  `scripts/k8s-smoke.sh` loses an accrual, lets Airflow find it and pays it.
* `tests/integration/test_listener_avro_accrual.py` — the e2e producer's Avro
  records: one accrual per offer after a lost `DEL`, the category minimum,
  JSON → DLQ; `tests/integration/test_seed_demo_data.py` — demo money by the
  same rules.
* `tests/e2e/test_full_cashback_cycle.py` (nightly) — the live money path:
  below-minimum purchase not paid, second purchase on the same offer not
  paid, a purchase returned in two parts.

### Operations page (2026-12)

* **Requests go through a table.** campaign_manager owns the admin panel, but the
  accrual engine is in transaction_listener and the quarantine files are on the
  ETL volume. The panel inserts into `operation_requests`; each executor takes
  its own rows with `FOR UPDATE SKIP LOCKED`. Not HTTP: the listener has no API
  and no authentication, and a request must survive the executor being down.
  Not Kafka: the panel shows the state of a request, so a table is needed anyway.
* **The table is the audit log.** Who, what, why, the outcome; rows are kept, the
  e-mail is copied so that the entry outlives the account.
* **The rules stay with the executor.** The panel never decides that a purchase
  is paid: the engine does, as for the commands. A refusal closes the request as
  `FAILED` and leaves the finding open.
* **Role, not permission.** The permission matrix can be edited by an admin and
  could hand payments to a marketer by accident; `require_role("ADMIN")` cannot.
* **A closing can be undone, a payment cannot.** `reopen` (migration 024) puts the
  item back into the list; it pays nothing by itself. It is offered only for the
  last closing in the journal and only while the offer is unused
  (`operation_requests_reopenable`): one offer has at most one open finding.
  Both the closing and its undoing stay in the journal.
* **The commands write to the same journal.** `app.unpaid`, `app.dlq` and
  `app.quarantine` add a finished row: they run when the executor may be down, so
  they do not queue. Nobody authenticates them: `requested_by` stays NULL and the
  name from `--by` is stored with a mark, so it cannot pass for an administrator.
  A closing done by a command can be undone on the page like any other.
* **A stuck request alerts.** Requests outlive a stopped executor, so nobody would
  notice one: `OperationRequestStuck` fires when the oldest waits over 30 minutes.
* **The DLQ topic is copied to `dead_letters`.** The topic stays the source of
  truth (the value is processed from the copy, `dead_letters_closed` still marks
  what is done); reading Kafka on every page view would take seconds.

## References

* `docs/AUDIT.md` — B21–B26, B38, B39, B45; stage C contract.
* `db_migrations/migrations/versions/009_money_integrity.py`, `db_migrations/tests/`.
* `db_migrations/migrations/versions/012_late_purchases_and_outbox.py`,
  `013_unpaid_purchases.py`, `014_dead_letters_closed.py`, `023_operations.py`,
  `030_customer_card.py`, `032_launch_approval_and_login_code.py`,
  `034_campaign_changes.py`;
  `services/etl/app/reconcile.py`, `services/etl/app/quarantine.py`,
  `services/transaction_listener/app/unpaid.py`, `app/dlq.py`, `app/operations.py`;
  `services/campaign_manager/app/api/operations.py`, `app/api/customers.py`,
  `services/etl/app/operations.py`.
* `services/transaction_listener/app/accrual/engine.py`, `app/listener.py`, `app/outbox.py`, `app/main.py`.
* `services/campaign_manager/app/api/campaigns.py`, `app/scheduling.py`,
  `app/api/ml_limits.py`, `app/fsm.py`.
* `services/recommendation_api/app/api/recommendations.py`,
  `app/bre/rules/budget_reservation.py`.
* `scripts/seed_demo_data.py`, `.github/workflows/ci.yml`.
