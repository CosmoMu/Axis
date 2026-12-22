# Moomoo Real Account Activity Mirror

After an operator reset, the first broker snapshot establishes a silent ID baseline. Existing
broker orders and fills are not recreated in AXIS activity tables or replayed to Discord; only
orders and fills first observed after that baseline become new AXIS records.

The background loops use wall-clock throttles after macOS sleep/wake so missed polling intervals
cannot replay in a burst. Once a session summary is published, later summary checks return from
the database without refreshing OpenD.

## Runtime

The mirror is strictly read-only and uses the existing local OpenD endpoint.

```text
FEATURE_MOOMOO_ACTIVITY_MIRROR_ENABLED=true
MOOMOO_ACTIVITY_ENV=REAL
MOOMOO_ACTIVITY_SECURITY_FIRM=FUTUCA
MOOMOO_ACTIVITY_ACCOUNT_TYPE=MARGIN
MOOMOO_ACTIVITY_ACCOUNT_IDS=
MOOMOO_ACTIVITY_RECONCILE_SECONDS=30
MOOMOO_ACTIVITY_SUMMARY_TIME_ET=16:15
```

An empty `MOOMOO_ACTIVITY_ACCOUNT_IDS` requires exactly one non-master, US-authorized account that
matches the configured environment, firm, and account type. Current production scope is the unique
REAL MARGIN account identified by the Owner as 8070. `CASH`, `TFSA`, and `SIMULATE` are excluded.
If that filter becomes ambiguous, the mirror fails closed. An exact OpenD account ID may be supplied
later only through `.env`; never commit it.

## Validation

Only the guild Owner and AXIS BOT may view `one_k_challenge`. Verify the live role permissions
and individual overwrites with `scripts/verify_discord_runtime.py`. An Administrator role bypasses
channel denies and prevents private delivery. Remove the bypass before resuming. Never synchronize
the channel with its member-visible category.

1. Confirm OpenD is running on `MOOMOO_OPEND_HOST:MOOMOO_OPEND_PORT`.
2. Run Discord Bootstrap dry-run and verify only `one_k_challenge` is missing.
3. Apply the forward Alembic migration.
4. Apply Bootstrap with the confirmed Guild ID, then restore `APPLY_CHANGES=false` and
   `DRY_RUN=true`.
5. Start AXIS BOT. The first reconcile is a quiet baseline.
6. Complete a small broker-side test fill and verify one matching private buy/sell/close entry. Order
   submission, cancellation, and rejection alone must not create a Discord message. Do not place the
   order from AXIS.

## Daily summary accounting

- The opening basis for a session is the immediately preceding US trading session's `post_fee_equity`.
- If an older summary has no stored `post_fee_equity`, AXIS derives it once as that summary's closing
  equity less the public-rate fees calculated for that prior session.
- Same-day morning/OpenD snapshots never replace the prior post-fee close. This keeps the next day's
  return denominator aligned with the balance available after the broker deducts the prior day's fees.
- If the preceding session has no summary for an account, AXIS shows the available closing balance but does not
  fabricate an opening balance or daily return.

## Deposit corrections

1. Verify the private channel, guild, bot author, original published message and matching summary.
   Keep the stored closing snapshot. Do not substitute a later account balance.
2. Verify the account currency, all broker fills, positions and fee estimate for the session.
   For a flat start and finish with complete intraday round trips and no other changes, the
   post-deposit trading basis in USD equals the pre-fee close less gross trading P&L. A residual
   balance may be part of that basis. It does not identify the FX rate or the deposit's USD value.
   Obtain the broker statement if transfers, carried positions or other charges are unresolved.
3. Pass the verified basis to `rebase_after_deposit(snapshot, opening_usd=...)`. This operation
   handles one flat account and leaves the close, fees, performance, fills and positions intact.
   Assign the returned JSON to the existing row. Edit the same Discord message with mentions disabled
   and verify the saved card against the persisted version. Preserve message IDs and publication time.
4. The corrected date uses that basis only once. The following trading session rolls forward the
   unchanged post-fee closing equity. Review new deposits separately because FUTUCA's cash-flow
   endpoint is unavailable.

## Failure behavior

- Any Moomoo account/order/fill/position read error fails the cycle; it never triggers a write.
- A first failure creates one System Alert; repeated failures are suppressed by the existing alert
  service. Recovery produces a recovery card.
- Discord send is completed before the database notification marker is advanced. A crash may retry
  the same pending event; broker IDs prevent duplicate database records.
