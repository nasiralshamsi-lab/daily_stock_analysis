# Four-floor paper research desk

A local, **paper-only** desk. It watches four research "floors" (Pump.fun, Robinhood, Fomo and Hyperliquid), applies six screening rules, and simulates long-only trades from setups that **you** approve. All floors share one $150 virtual balance.

* It has no trading APIs, no wallet keys and no order endpoints. The only network calls are `GET https://api.dexscreener.com/latest/dex/pairs/{chainId}/{pairId}` and `POST https://api.hyperliquid.xyz/info` with `{"type":"l2Book"}`. Any other URL, including `/exchange`, raises `ExecutionBlocked` before a connection is opened.
* **WATCH is not a fill.** A paper fill needs all of these:
  1. a row in `approvals.csv`;
  2. a quote observed **after** the approval;
  3. gates that still pass with the same verdicts as the approved snapshot;
  4. room under every risk cap.
* An unattended run with no approvals only collects data.
* Results are simulated. Fees and slippage on real tokens can be far higher than the model assumes.

## Files

| File | Purpose |
| --- | --- |
| `floors.py` | Everything: collection, gates, paper desk, report, CLI |
| `config.json` | Gates, risk limits, costs, interval, HTTP retry, Jev settings (all editable) |
| `watchlist.csv` | `floor,chain,token_id,pair_id,label`, with one row per candidate |
| `approvals.csv` | Your human-reviewed setups (see below) |
| `manual_snapshots.csv` | Verified manual observations for pools DEX Screener doesn't cover |
| `tests/` | Synthetic-fixture tests (no network) |
| `output/` | `snapshots.csv`, `decisions.csv`, `trades.csv`, `equity.csv`, `state.json`, `raw/*.json`, `report.html` |

## Setup

```powershell
py -3 -m pip install -r requirements.txt     # macOS/Linux: python3 -m pip ...
py -3 -m pytest -q
```

### Watchlist

* `floor` must be one of `Pump.fun`, `Robinhood`, `Fomo` or `Hyperliquid`. Floors are research labels, not wallets.
* `chain` is DEX Screener's `chainId` (e.g. `solana`, `base`). `token_id` is the **base token contract**. `pair_id` is the exact pool/pair address.
  * The desk checks that `baseToken.address` and `chainId` in the response match. A mismatch is SKIPPED, never substituted.
* Tokens are deduplicated by chain and contract. If the same token is listed on several floors, the first row is its primary floor and the others are shown as "also on".
  * `0x…` addresses are compared case-insensitively. Solana addresses are case-sensitive.
* Hyperliquid rows use `chain=hyperliquid` and `token_id=pair_id=BTC` (or `ETH`). They are **observation-only**: the desk records the best bid/ask and top-of-book depth, never as pool liquidity, and never trades them.
* For a pool DEX Screener doesn't support, set `pair_id=MANUAL` and add rows to `manual_snapshots.csv`. Each row needs a UTC `observed_at_utc` (with a trailing `Z`) and a non-empty `source` and `verified_by`. Otherwise the row is skipped.

## The six rules (pool tokens)

| Rule | Passes when |
| --- | --- |
| R1 | liquidity ≥ $40,000 |
| R2 | 1h volume > $50,000 |
| R3 | 5m change < +10% (missing data means reject) |
| R4 | 1h buys > 0 and sells < 2 × buys |
| R5 | fewer than 2 closed losing paper trades in this chain/contract this session |
| R6 | a verified, fresh market observation (DEX Screener or a verified manual snapshot). At ticket time the approval must also say `social_only=no` |

The boundaries are exact, and the tests pin them: $40,000 liquidity passes, $50,000 volume fails, +10.00% fails, and sells equal to 2 × buys fails.

* Missing fields, fetch errors, token mismatches or data older than `max_data_age_seconds` mean SKIP.
* DEX Screener's pair endpoint gives no source timestamp, so its freshness is measured from **retrieval time only**. Every decision row says so. Retrieval time alone does not prove the source is fresh.
* WATCH candidates are ranked by 1h volume ÷ liquidity, highest first. Ties go to the higher liquidity.

## Approving a setup

1. Run `scan`. Pick a WATCH row and note its `snapshot_id` from the console or `output/decisions.csv`.
2. Review the contract yourself (transfer restrictions, ownership concentration and so on) and define your setup.
3. Add a row to `approvals.csv`:

```
approval_id,snapshot_id,approved_at_utc,chain,token_id,trigger_type,entry_trigger,stop,target,contract_reviewed,social_only,setup_note,reviewer
A1,20261213T223000Z-1a2b3c4d,2026-12-13T22:31:00Z,solana,<token>,at_or_above,1.00,0.95,1.10,yes,no,reclaim of 1.00 after base,me
```

### Rules for an approval

* Every field is required, and `0 < stop < entry_trigger < target`.
  * `trigger_type` is `at_or_above` for a breakout or `at_or_below` for a pullback.
* The approval **expires** in any of these cases:
  * after `approval.ttl_seconds` (300) without a fill;
  * when any gate verdict differs from the approved snapshot's;
  * when the session halts or ends.
* Each `approval_id` resolves once (FILLED, SKIPPED or EXPIRED). The outcome is saved to `state.json` before anything else happens, so **a restart cannot fill it twice**.
* While the trigger isn't met, each cycle logs `TICKET_UNFILLED`.

## Paper model (defaults in `config.json`)

* **Account and limits:**
  * long-only, $150 shared cash, no leverage;
  * at most 5 positions, and one position per token;
  * 10% of equity per token and 30% total exposure.
* **Planned-loss cap per trade:** 1% of equity, sized as `(price − stop) + price × 2 × (fee + slippage)`. In the guide's example ($1 entry, $0.95 stop, 2% round trip), risk allows 21.43 units but the 10% cap limits size to **15**. A test checks this.
* **Costs:** 0.5% fee and 0.5% slippage per side, plus an optional `fixed_fee_per_side`.
  * Entries fill at observed price × (1 + slippage). Exits fill at observed × (1 − slippage).
  * Mid-quotes are never used as fills.
* **Stop exits** use the **observed adverse price** (e.g. a gap to 0.90 through a 0.95 stop), not the stop level.
* **Missing quotes:** a position without a fresh quote stays OPEN and is logged `UNRESOLVED`.
* **Equity** is cash plus open positions marked at the last fresh price, less modeled exit costs. New entries stop for the session once equity ≤ $142.50 (`halt_drawdown_pct` 5%).
* **Session end:** entries stop, and positions are marked (`end_of_session: "mark"`) or closed (`"close"`) at fresh quotes. Positions without a fresh quote stay OPEN.

## Jev (optional)

`jev.enabled=false` by default. Without Jev, every fill is labelled `MANUAL`, and your approval row is the human review.

The TypeSafe API's request/response format was **not** verified while building this, so no TypeSafe call is hard-coded. To enable Jev:

1. Write an `api_call(state_text, question) -> probability` adapter from the current TypeSafe docs.
2. Pass it as `JevReviewer(cfg["jev"], api_call=...)`.
3. Set `TYPESAFE_API_KEY` in your environment.

How the reviewer behaves:

* It asks two questions: (A) complete verified evidence and a documented setup, and (B) entry based solely on a social post. A fill needs A ≥ 0.80 and B ≤ 0.20.
* Invalid probabilities, a missing key, a missing adapter or any error block the ticket. Errors are logged by type only, so no secrets reach the logs.
* Jev can only block. It never overrides the numeric gates, the contract check or the risk caps.
* Don't claim a Jev integration until you've wired and tested the adapter.

## Commands

```powershell
py -3 floors.py check-data          # fetch each source once; exit 2 if any is not OK
py -3 floors.py scan                # gates + WATCH ranking; writes snapshots/decisions
py -3 floors.py paper-step          # scan, manage exits, process approvals, record equity
py -3 floors.py run --minutes 15    # pilot: cycle every 5 min, then end the session
py -3 floors.py report              # output/report.html (local, read-only, no external assets)
py -3 floors.py new-session         # archive output/ and start a fresh $150 session
```

* Start with the 15-minute pilot and inspect the timestamps and rejection reasons.
* Then run `new-session` followed by `run --minutes 450` for a 7.5-hour session. A finished session refuses another `run` until you start a new one.
* If a cycle is late (sleep, network loss), a `GAP` row is logged. Missed intervals are never back-filled.
* The computer must stay awake and the process running.

## Tests

```powershell
py -3 -m pytest -q
```

The tests use synthetic fixtures with a fake clock and fake HTTP; nothing touches the network. They cover:

* gate boundaries;
* deduplication and case rules;
* the two-loss block;
* the risk, exposure and position caps;
* stale, missing, mismatched and unverified data;
* fee and slippage math;
* stop exits at the adverse price;
* approval TTL, gate change and missing fields;
* the social-only veto;
* restart without a duplicate fill;
* the drawdown halt;
* Jev validation;
* the run schedule and gap logging;
* HTML escaping;
* blocked execution endpoints.
