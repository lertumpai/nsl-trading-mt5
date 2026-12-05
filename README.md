# NSL IQ Option

Python broker adapter with a native desktop GUI and interactive terminal. It supports credential login, practice/real balance selection, dynamic binary/turbo symbol discovery, manual CALL/PUT orders, a durable SQLite order journal, and settlement/history recovery. See the [redesign specification and implementation tasks](.spec/spec_1/spec.md).

The protocol is based on public client source and authenticated broker checks. **Login, balances, binary/turbo discovery, all five EURUSD chart timeframes, and a user-approved one-minute EURUSD practice order (acceptance, settlement/history, and journal recovery) were verified against IQ Option on 2026-10-13.** Account verification challenges are detected and reported; OTP completion is not implemented until its actual flow is verified. See [protocol evidence and limitations](docs/protocol.md).

## Install and run

Requires Python 3.11 or later. Development tests were run on Python 3.14.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[gui]'
.venv/bin/nsl-iqoption-gui
```

Open **Account**, enter your identifier and password, and select **Connect account**. On macOS, check **Remember account and sign in at startup** before connecting to save one account in Keychain after a successful sign-in. On the next launch the desktop uses that account to sign in automatically. **Forget saved account** removes the Keychain entry and turns off future automatic sign-ins. **Disconnect** ends the current session. The password field is masked and cleared when sign-in begins. Broker verification challenges still appear in **Account**.

The **Markets** screen shows balances, searchable markets, binary/turbo and OTC filters, a price chart, and the manual order ticket. Select a product and click **Add to Watch** to follow it in **Dashboard**. The Watchlist shows the latest 1m price, update time, feed status, and product-specific payout and expiry. Select a row to change the Dashboard chart or remove the product. Watchlists are saved per account in the local SQLite journal database.

Both screens use the same chart and candle cache. Choose **1m, 5m, 15m, 1h, or 1day**, switch between candles and a close-price line, hover for OHLC values, scroll to zoom, drag to view earlier candles, or select **Latest** to reset the view. Optional indicators include SMA (20), Bollinger Bands (20, two standard deviations), and Wilder RSI (14). The worker uses WebSocket candle updates when available and batches chart and Watchlist changes over about 50 ms. The Watchlist shows **Streaming** when it is displaying a fresh push or **Polling** when it has fresh polled data. The worker continues fetching history about every three seconds, with bounded concurrency and backoff after a failure. Binary and Turbo for the same active share both paths at the same timeframe. Closed markets can still show available historical candles, and stale prices are marked in the Watchlist. See [stream compatibility and verification](docs/protocol.md#price-stream).

Chart timeframe and **Trade expiry** are independent. The expiry selector combines the symbol's advertised short and long durations, so **1m** is available even when you select its Binary row, provided the account also lists a supported Turbo product for that symbol. One-minute trades route to Turbo (option type 3); longer Binary trades preserve their own metadata, payout, eligibility, and option type. Unsupported durations are never invented. The selected expiry preview shows the aligned broker expiration and purchase-window countdown, so a 1m selection can expire at the next eligible minute boundary rather than exactly 60 seconds after clicking.

Select **Higher** (CALL) or **Lower** (PUT), enter a stake (with increment, decrement, half, and double controls), choose an expiry, and select **Review order**. The ticket shows the broker payout and estimated profit/total return when fresh payout metadata is available. These are estimates; recorded settlement uses the broker result. Purchase-cutoff and expiry lines appear on the chart when within its visible time range. Open positions for the selected symbol and balance show a countdown below the chart; **Positions** opens the order history.

The review displays the frozen account, amount, direction, and exact expiration. Canceling sends nothing; **Place practice order** or **Place real order** submits that intent once. An expired purchase window disables submission.

The **Orders** screen shows recorded status, broker ID, and results. Select an accepted or unknown order and choose **Refresh selected status** to reconcile it against broker history. Prepared intents can be reviewed from this screen. If unresolved orders exist on the selected balance, review them before checking **Reviewed unresolved orders** on the ticket to allow another intent.

The app header shows the selected account's latest broker balance. **Orders** and the position summary below the chart show an estimated plus, minus, or flat result for open positions once the broker entry and a fresh price are available. The Orders table switches to the broker-reported net P/L on settlement. Balance and order events trigger an immediate balance read, and the app also polls every three seconds to recover missed events.

Broker requests and the SQLite journal run in a background worker. The UI stays responsive during login, refresh, and submission. Closing the window cancels the current operation, closes the broker session, and preserves any uncertain order state. Run one interface per journal at a time.

### Replay a market on the candlestick chart

Open **Plans → Replay**, search for a Binary symbol, choose **Pullback** or **Trend Following**, and set **From** and **To** in the displayed time zone. **Add favorite** saves a symbol locally. **Favorites only** filters the Binary symbol list to those saved symbols. With **IQ Option history**, Replay loads closed one-minute OHLC bars across the chosen dates and plots them on the chart. Use **Play candles**, the timeline, or a decision row to move through the chart. Replay saves the result and its candles together.

Broker Replay estimates fills using candle open/close prices and the currently advertised product settings. IQ Option's candle response does not contain historical payout or tick-level fill evidence. The bundled **Local recording** is synthetic and works without an account. **Open JSON** accepts another recording in the [bundled format](src/nsl_iqoption/data/replay-demo.json).

### Backtest the US Open 5-minute plan

Open **Plans → Backtest**, enter the FX symbols in priority order and set the New York dates. Use IQ Option history while connected, or open one or more recording JSON files. The input needs regular Turbo instruments with closed candles at the plan's interval. Optional exact quotes and `news_events` use Unix seconds. Run the backtest, then export the Markdown report and its decision and daily coverage CSVs.

The [US Open trading plan](docs/us-open-5m-plan.md) uses Bollinger Bands + RSI, a shared three-symbol risk budget and a simulated 300-second contract at 85% payout. The [January–November 2026 report](reports/us-open-5m-2026-jan-nov.md) shows the assumptions, data sources and late-period results.

Choose **Martingale · recover losses + $1** and enter the starting bankroll to test the same signals with $1 base stakes and payout-adjusted recovery stakes. The terminal equivalents are `--martingale --bankroll 200`. The [Martingale plan](docs/us-open-5m-martingale-plan.md) specifies the rounding and loss tracking, and the [year-to-date report](reports/us-open-5m-martingale-2026-ytd.md) records the largest stake, drawdown and decisions.

Choose **1m Watch · 5 pairs · Martingale** or run the terminal backtest with `--watch` and five 60-second recordings. The plan ranks CALL and PUT on EURUSD, GBPUSD, USDJPY, USDCHF and USDCAD each minute and simulates the highest-ranked choice. The [1m Watch report](reports/us-open-1m-watch5-martingale-2026-ytd.md) includes the entry rules, return and portfolio stop. The decision CSV records all five estimates for each ranked minute.

The Watch controls default to a 55% estimated win chance and three recovery steps after the $1 base stake. Use `--watch --min-win-percent 55 --max-recovery-steps 3` in the terminal for the same settings. The replay resets the next stake to $1 after a loss on the last recovery step. See the [capped Watch backtest](reports/us-open-1m-watch5-55-cap3-2026-ytd.md).

For an entry on every ready minute, select **Every candle** and a two-hour or three-hour US Open window. The sizing fields accept the bankroll, assumed payout and number of recovery steps, and show the cash needed to place the last recovery stake. To reproduce the [nine-recovery-step comparison](reports/us-open-1m-watch5-every-candle-9-recovery-2026-ytd.md), pass `--every-bar --session-hours 2 --compare-session-hours 3 --bankroll 2189.96 --max-recovery-steps 9` with five one-minute recordings that cover the three-hour window and its 80-minute warm-up.

Select **Online logistic regression (ML)** as the Watch decision model or add `--ml` to the terminal backtest. The model estimates the next minute's up, down and tie probabilities and updates after expiry. Recordings can include the 31 calendar days before the start date for initial training. The [ML backtest](reports/us-open-1m-ml-watch5-9-recovery-2026-ytd.md) uses pre-training data from December 2025 and the same 2026 trade settings.

Choose **EURUSD Focus · 1m · fixed $1** to test one of four entry rules on EUR/USD. The [EUR/USD technique study](reports/us-open-eurusd-1m-techniques-2026-ytd.md) ranks these rules on January–August 2026 and shows their September–December test results at an assumed 83% payout. Reproduce the study with `.venv/bin/python -m nsl_iqoption.eurusd_study --recording .runtime/us-open-ml-session3-m1-eurusd-2026-ytd.json --output reports/us-open-eurusd-1m-techniques-2026-ytd.md`.

Run both sets of saved recordings with the terminal command below. The comparison uses IQ Option candles alone.

```sh
.venv/bin/python -m nsl_iqoption.backtest_cli --from 2026-01-01 --to 2026-11-30 \
  --recording .runtime/us-open-full-eurusd-2026.json \
  --recording .runtime/us-open-full-gbpusd-2026.json \
  --recording .runtime/us-open-full-usdjpy-2026.json \
  --comparison-recording .runtime/us-open-iq-eurusd-2026.json \
  --comparison-recording .runtime/us-open-iq-gbpusd-2026.json \
  --comparison-recording .runtime/us-open-iq-usdjpy-2026.json \
  --output reports/us-open-5m-2026-jan-nov.md
```

### Run saved plans on IQ Option Practice

1. Select an IQ Option **Practice** balance, then use **Plans → New plan** to choose a broker market, strategy, timeframe, expiry, and stake.
2. Choose **Run plans…**, select one or more plans with Shift or Command/Ctrl, and use **Review & Start Practice**. **Round limits** opens the optional account limits, including one submission per pair.
3. Confirm the reviewed balance, products and limits. The worker subscribes to the selected plans and evaluates closed candles. Practice Auto uses fresh broker time, product eligibility, payout, original cutoff and shared exposure checks on every order.
4. Pause individual plans, pause the round, or click **Stop Auto**. **Orders → Refresh selected status** reconciles an unresolved order. After settlement, **Run plans… → Export report…** compares the journal against broker history and saves a Markdown report.

**Delete plan…** removes a selected plan from the workspace and keeps its versions for order and report history. Deleting an enrolled plan stops that plan's new submissions. Other enrolled plans can continue in the same round.

Replay and running plans are independent. The Watchlist is for browsing markets. Reopening the app leaves auto submissions paused. The desktop also starts with `.venv/bin/python -m nsl_iqoption.gui`.

The two-pair authenticated pilot was confirmed for EURUSD Turbo and USDJPY Turbo, then stopped before placing orders. The report records a mismatch or insufficient evidence when history verification is incomplete. [Protocol evidence](docs/protocol.md#multi-pair-practice-auto) · [IQ Option terms](https://iqoption.com/en/terms-and-conditions)

## Terminal interface

```sh
.venv/bin/nsl-iqoption
```

Credentials are entered at a masked local prompt.

```text
iq> login
IQ Option identifier: your-account@example.com
Password:
iq> balances
iq> symbols --refresh
iq> symbols EURUSD --open
iq> prepare EURUSD-OTC turbo call 1.00 1
```

Use a symbol/product and duration actually returned for your account. `prepare` displays the exact expiration and saves an intent without sending an order. Submit the displayed local ID:

```text
iq> submit LOCAL_ID_FROM_PREPARE
Type submit to place this order, or press Enter to cancel: submit
iq> order LOCAL_ID_FROM_PREPARE
iq> orders
iq> logout
iq> quit
```

`trade SYMBOL PRODUCT DIRECTION AMOUNT MINUTES` combines preparation and review. It still requires typing `submit` before sending. Default balance selection is practice. Real balances require explicit `balance ID --real` in the current session; every order review displays the mode, currency, and frozen balance ID.

Orders interrupted after transmission may have started become `UNKNOWN` and are never resent automatically. Reopening the journal preserves that state. Inspect `orders` and `order ID`; an intentional new order on the affected balance requires `--ack-unknown`. History reconciliation requires a known broker ID or an echoed request ID, so similar-looking trades do not turn uncertain submissions into a claimed success.

## Configuration

```sh
.venv/bin/nsl-iqoption --help
.venv/bin/nsl-iqoption --auth-style legacy --timeout 15
.venv/bin/nsl-iqoption-gui --auth-style legacy --timeout 15
```

`modern` uses the candidate `authenticate` WebSocket envelope; `legacy` selects the older `ssid` envelope explicitly. Read-only initialization tries version 4.0 then 3.0 on an incompatible schema/request. Orders are sent once with version 1.0; there is no order retry or protocol fallback after sending.

The default journal is `.runtime/orders.sqlite3`. Preserve it to retain recovery information. Runtime data, logs, private captures, and virtual environments are ignored by Git. Use one running terminal per journal.

## Importable API

```python
from decimal import Decimal
from nsl_iqoption import IQOptionClient, OrderInput, Product

async def inspect(identifier, password):
    client = IQOptionClient()
    try:
        session = await client.login(identifier, password)
        catalog = await client.list_symbols(refresh=True)
        return session, catalog
    finally:
        await client.close()
```

`prepare_order(OrderInput(...))` returns a journaled intent. `submit_order(local_id)` is the explicit trading action for application callers. The terminal handles the review prompt; API callers must obtain the user's trade instruction before invoking it.

## Tests

```sh
.venv/bin/python tests/run_use_cases.py
```

Tests use synthetic fixtures, temporary SQLite databases, an offscreen Qt GUI and a local HTTP/WebSocket broker. The runner exits nonzero for failures or skipped cases. Coverage includes login and saved credentials, Watchlist and charts, Manual orders, both strategies and chart playback across five Replay markets, and a Practice round with two open positions, shared exposure, stop races, and restart and reconciliation.

Use `--play` to watch the desktop use cases in a native Qt window, or add `-k practice_auto` to watch only the multi-pair Practice workflow.

```sh
.venv/bin/python tests/run_use_cases.py --play --step-ms 650
.venv/bin/python tests/run_use_cases.py --play -k practice_auto
```

Initial expiration support is limited to metadata-listed 1–5 minute turbo durations and binary durations in 15-minute steps. Missing eligibility, currency precision, or expiration information blocks order preparation. Payouts use the product commission in broker initialization. Missing commissions may use an optional background lookup; unknown payouts do not delay eligibility or order preparation. The minimum order body was accepted for the verified practice Turbo order. Other accounts/products and real-money execution still require separate validation; extra quote/payout fields are not added speculatively.

The binary options controls follow [IQ Option's published binary trading flow](https://blog.iqoption.com/en/how-to-trade-binary-options-an-a-z-guide-from-iq-option/). This is a binary/turbo workspace, not full platform parity: Digital/Blitz products, strike-price selection, early selling, drawing tools, and the complete indicator library are not implemented. EURUSD candle transport passed authenticated read-only checks for all five supported timeframes; other instruments and closed-market history need separate validation. See [protocol notes](docs/protocol.md).

The approved practice verification used EURUSD, Higher/CALL, a one-minute expiry, and a 30 USD stake. The broker accepted and settled exactly one order as a draw: 30 USD returned, net profit 0 USD. Broker history matched the stake, direction, expiration, and quotes, and reopening the journal preserved its settled state. Private evidence is saved in the ignored `.runtime/practice-verification-result.json` and `.runtime/practice-verification.sqlite3`; the latter contains only the verified order. To inspect it in the desktop, use `.venv/bin/python -m nsl_iqoption.gui --journal .runtime/practice-verification.sqlite3`, then log in. No credentials are saved in either artifact.
