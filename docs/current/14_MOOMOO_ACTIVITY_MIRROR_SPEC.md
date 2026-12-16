# AXIS Moomoo Activity Mirror — Current Specification

## Purpose

`💰・真实账户记录` is a private, read-only record under `🟢・会员专区`. It mirrors the Owner's real-account
orders, fills, current positions, and a post-close daily summary into Discord so the Owner and AXIS
  Managers can follow the challenge without operating the broker from Discord.

## Access

- Visible only to Owner, `Manager`, and `AXIS BOT`.
- `@everyone`, `Newcomer`, and `Member` are explicitly denied access.
- Owner and Manager may write; the Bot publishes compact AXIS-style Discord embeds with paginated
  summaries.

## Broker boundary

- Production source: local Moomoo OpenD, the unique `FUTUCA / REAL / MARGIN` US-authorized account
  identified by the Owner as account 8070. `CASH`, `TFSA`, and `SIMULATE` are excluded.
- Account IDs are never displayed or stored raw. AXIS stores only one-way masked references.
- The mirror exposes no place, modify, cancel, unlock-trade, or risk-management operation.
- KLY, manual Moomoo actions, and other external actions are treated identically because the broker
  is the source of truth.
- The first successful reconcile establishes a silent baseline. Historical orders/fills are stored
  for the current-day summary but are not replayed as a burst of Discord notifications.

## Live events

- Only actual fills are published; submitted, cancelled, and rejected order states remain internal.
- Buy fills use a compact `买入 · 合约 @价格 / 数量` card.
- A later buy for an already-open instrument is classified as `加仓`, not a second opening card. The
  card shows the new fill quantity, total position quantity after the fill, and the updated
  quantity-weighted average cost. Split executions sharing one broker order remain one aggregated
  event and therefore cannot create artificial add-on cards.
- Partial sell fills use `卖出`, tracked average cost, fill return, quantity, and the fraction sold.
- A sell that reduces the tracked position to zero uses `清仓` and shows cumulative realized return
  and dollar P/L for that completed contract cycle.
- Buy cards use restrained AXIS green; profitable partial exits use yellow, profitable closes use
  green, and losses use red. Price and return remain the strongest visual elements.
- Every newly observed fill is mirrored idempotently using masked account + broker fill ID. If AXIS
  does not possess a reliable tracked cost basis, unavailable return fields remain `—`.
- Reconciliation defaults to 30 seconds and reports failure/recovery through System Alerts.

## Optional private position alerts

The real-account mirror can watch one open US equity call. Arming is local to the running
instance. Keep the private file `var/private/position_watch.json` outside Git with mode 0600.
Without that file, the mirror makes no additional quote requests. Bind the plan to `guild_id`,
`channel_id` (the configured `one_k_challenge` room), masked `account_ref`, and the exact OpenD
`code`. Set `upper` and `lower` to lists of stock price strings. Optional `recovery` enables
support recapture alerts and `bid_floor` sets a premium warning price. First observations
establish the baseline. The watcher persists its own latest values and daily receipts in the
same file. To disarm manually, replace the file atomically with `{"stopped":true}`.

- Use the mirror's successful REAL snapshot for quantity, average cost, and unrealized P&L.
  A changed average cost resets the premium baseline. No extra trade connection is opened.
- During US regular hours, compare completed five-minute closes reconstructed from five
  contiguous regular-session minutes. Evaluate the option bid against cost and the optional
  warning level on each poll. When the trade snapshot is old, check the timestamped book.
  Skip stale or invalid quotes. Brief moves between polls may be missed.
- Coalesce simultaneous events and report each condition once per Eastern trading day.
  Validate private visibility before delivery. Alerts go only to the real-account record.
  These observations do not enter strategy results or initiate broker operations.
- A missing, closed, short, or combined position in a valid matching account snapshot, or
  expiry, ends the watch. Re-entry requires a new plan. An account mismatch blocks delivery.

## Daily summary

- Runs at `16:15 ET` on U.S. trading days and publishes once per session date.
- Includes the prior session's after-fee balance as the current session opening baseline, current
  commission/transaction fees, before-fee closing balance and return, after-fee closing balance and
  return, plus current positions with cost/current price/unrealized P&L when supplied by Moomoo.
- The calculated after-fee closing balance is the next trading session's opening baseline. Weekends
  and holidays therefore retain the most recent prior published session rather than creating a new
  baseline.
- `FUTUCA` does not expose either `order_fee_query` or account cash-flow queries through OpenD. AXIS
  therefore calculates USD fees from the configurable current Moomoo Canada public schedule instead
  of fabricating broker-returned fee data. Defaults are: US options `$0.65/contract`, `$1.00/order`
  minimum; US stock commission `$0.0049/share`, `$0.99/order` minimum; US stock platform fee
  `$0.005/share`, `$1.00/order` minimum; and sell-side SEC fee `$0.0000206 × proceeds`, `$0.01/trade`
  minimum. Split executions from one broker order are charged once after aggregation.
- The card footer identifies the fee basis. All fee rates are environment-configurable so a broker
  pricing change does not require business-logic changes; actual broker statements remain the final
  authority if a third-party charge differs from the published schedule.
- The summary also shows the session win rate, average winning return, and average losing return. These
  metrics include only complete position cycles whose final close occurred during that session:
  profitable closes divided by all closes for win rate, the arithmetic mean of profitable completed
  cycles for average winning return, and the arithmetic mean of losing cycles for average loss. Open positions
  and partial exits are excluded until the position reaches zero. Trade-return metrics are based on
  execution prices before fees because total account performance already presents fees separately.
- All account totals use USD. The opening basis is the immediately preceding US trading session's
  after-fee close. Older records without a net close are reduced by the previous session's estimated
  fees once. If a trading day is missing, the opening and returns stay unavailable until verified.
- When the owner reports a deposit, reconcile the USD basis against the original close and fills.
  A verified flat-account correction is labeled as reconstructed. Keep the deposit out of trading
  P&L and preserve the actual after-fee close for the next session. A forced replay returns the
  corrected snapshot. OpenD cannot automatically identify Canadian account inflows in this setup.
- Daily executions are deliberately omitted from the close summary because buy/sell/close activity is
  already published as live event cards.
- Missing broker fields display `—`; AXIS never fabricates unavailable values.
- The Discord embed paginates current positions without changing the underlying snapshot. Raw fills
  remain in the database for reconciliation and audit but are not rendered in the close summary.

## Feature gate

The module is independent from Owner Personal Moomoo Execution and AXIS LAB. Enabling the mirror
does not enable broker writes, auto-follow, Model A/B, or personal risk automation.
