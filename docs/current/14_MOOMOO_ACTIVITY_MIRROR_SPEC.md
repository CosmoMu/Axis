# AXIS Moomoo Activity Mirror — Current Specification

## Purpose

`💰・真实账户记录` is a private, read-only record under `🟢・会员专区`. It mirrors the Owner's real-account
orders, fills, current positions, and a post-close daily summary into Discord for the Owner.

## Access

- Only the guild Owner and `AXIS BOT` may access the channel.
- Deny `@everyone`, `Newcomer`, `Member`, and `Manager` access, including history.
- Before sending fills, position alerts or daily summaries, check the effective role permissions and
  individual overwrites. Block delivery if another role or user can view the channel.
- Discord Administrator bypasses local denies. A role with Administrator can read existing history
  even while AXIS blocks new messages. Verify effective permissions after every role change.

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

## Automatic private position alerts

The production account mirror automatically follows open US positions in the existing private
real-account channel. The same successful REAL snapshot powers both fills and alerts. The watcher
never opens a trade connection or writes to the broker. FLOW alerts, performance and account
positions remain independent.

- Keep `var/private/position_watch.json` outside Git in the running instance, mode 0600. Bind
  `mode` = `auto`, the configured `guild_id`, `channel_id` (one_k_challenge) and the unique
  masked `account_ref`. Start with an empty `positions` object. Never store a raw account ID.
  Missing configuration or `{"stopped":true}` disables the watcher. A manually scoped single
  Call configuration remains opt-in for that contract only. Preserve the private file on upgrades.
- One private overview per instrument, holding cycle and Eastern session. A quantity or cost change
  updates that overview in place. A valid flat snapshot clears the position while leaving automatic
  discovery armed. A later re-entry starts over. Within one poll a close and reopen can also be
  distinguished when new fills reconcile to the reported quantity. A new trading day rebuilds levels.
- Check the unique account, guild, exact room, category and private permissions before delivery.
  Skip snapshots older than 30 seconds. Process quotes only during regular US sessions, including
  early closes. No quote requests while flat. OpenD reads are batched and candles shared by root.
  Missing data is shown as unavailable and retried. The first observation establishes a baseline.
- Track shares, single Calls and Puts, and recognizable multi-strike and calendar combinations.
  Ignore individual combo legs. Short positions and combinations get underlying alerts only.
- **SPXW automatic watches** use actual SPY ETF quotes and completed candles for reference
  levels, including SPXW spreads. The overview and crossing cards label these prices as SPY.
  Never scale the SPXW strike or use it as a SPY level. Keep the exact SPXW option and its
  original index owner for book validation, cost recovery and premium warnings. When SPY data is
  missing, retry without fabricating levels or suppressing an available SPXW bid.
  On transition, reset old chart thresholds, last close and chart receipts, retaining the
  holding cycle, overview message, bid and premium receipts. The first SPY close establishes
  the baseline. Ordinary SPX, manual watches, research, FLOW and execution remain independent.
- At the first valid completed five-minute boundary, freeze up to three observed reference levels
  per side using the last block, recent confirmed pivots and nearby strike. A complete session
  prefix also permits session extremes, the first 15-minute range and volume-weighted typical price.
  Missing or incomplete candles never trigger a crossing. Check five-minute closes for breaks above
  resistance, below support and recoveries of support. No intrabar spot substitution.
- Independently poll fresh long-option bids against average cost and a warning at 70% of cost
  rounded to the nearest cent. A cost change resets the bid baseline. The 30-second cadence can
  miss moves between observations. These thresholds never place stops or imply executions.
- Combine simultaneous events, once per condition per holding cycle and day. Retry unsent events
  for up to two minutes while the same position is open, checking recent bot messages first.
  Watch health events include `position_watch_auto_ready`, `position_watch_plan_sent`,
  `position_watch_alert_sent`, `position_watch_item_failed` and `position_watch_failed`.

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
