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

Broker requests and the SQLite journal run in a background worker. The UI stays responsive during login, refresh, and submission. Closing the window cancels the current operation, closes the broker session, and preserves any uncertain order state. Run one interface per journal at a time.

### Replay strategies offline

Open **Plans → Add demo plans → Replay → Run replay** to run five sample plans in one batch without signing in. The bundled recording contains synthetic 1m and 5m bars and minute-boundary quotes for EURUSD-OTC, GBPUSD, USDJPY, AUDUSD, and USDCAD. Each plan starts with its own simulated account. Use **New plan** to choose the market, product, timeframe, expiry, and either Pullback or Trend Following, then run the saved plan on its own or with the other matching plans.

Replay evaluates only closed candles. Calibration bars warm up the strategy and results count within the selected evaluation interval. Coverage measures the proportion of scheduled candle closes in that interval that had enough contiguous data for the strategy. Entries and settlements use recorded quotes at the simulated entry and expiry timestamps. The optional candle proxy setting uses a bar's open for entry or close at expiry when an exact quote is absent and labels those settlements as estimated. Net P/L and drawdown use realized simulated settlements. View the per-bar decision log and saved version in **Replay**. Editing strategy or risk settings creates a new version while renaming a plan keeps its existing results.

**Open JSON** accepts local recordings in the [bundled fixture format](src/nsl_iqoption/data/replay-demo.json). Supply `source`, candle `series`, and product `instruments` with historical `windows` for payout, expiry, and cutoff. `quotes` maps active IDs to `[Unix seconds, price]` pairs in UTC. A recording with missing evidence can still run and report why it could not meet the criteria. The [Task 2 notes](.spec/spec_1/task_2.md) describe the strategy rules and test scope.

### Observe live signals

Connect to IQ Option and select an account balance. Open **Plans → Observe**, select one Replay-passed plan or **All Replay-passed plans**, and choose **Start Observe**. The current version of each plan needs a passing Replay. For demo recordings, a synthetic active ID is replaced only by a unique identical ticker and product from the connected account catalog, preserving the distinction between OTC and regular markets. Any market the account does not list is reported as unavailable.

**Dashboard → Decision Log** shows **Would enter**, **Skip**, and **Wait** after a new closed broker candle is received. Select an event to inspect the source candles, strategy evidence, payout, original expiry and purchase cutoff, and the risk checks. Observe uses the account balance and orders visible in the local journal as read-only inputs and never prepares or transmits orders. The Dashboard watchlist shows the active Observe markets alongside any manually watched markets. Use **Pause selected** or **Pause all** in Plans. Disconnecting, changing the selected balance, or editing a plan's strategy/risk version pauses the affected runs. Runs and recent decisions are stored locally per account. The [Task 3 notes](.spec/spec_1/task_3.md) describe the test scope.

You can also launch the desktop with `.venv/bin/python -m nsl_iqoption.gui`. Qt is an optional dependency; a terminal-only installation can use `pip install -e .` without the `gui` extra.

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
.venv/bin/python -m unittest discover -s tests -v
```

Tests use synthetic fixtures, an offscreen Qt GUI, and a local HTTP/WebSocket server. They never call IQ Option or place broker orders. Desktop tests are skipped if the optional Qt dependency is absent. They cover candle parsing and timeframe requests, indicator calculations, chart response routing/cancellation, independent expiry selection, password masking/clearing, per-product metadata, real-balance selection, canceled/confirmed reviews, expired windows, unknown-order handling, and access to the broker on its worker thread. Live acceptance requires checking authenticated balances and symbols against the normal client, then submitting one user-selected practice order and comparing its ID, fields, and settlement. No live order test runs implicitly.

To watch the automated Qt workflow on macOS, run this from the project directory. It opens a separate window with a fixture broker and temporary journal, adds five plans, runs Replay, starts Observe, opens a skip reason in the Decision Log, and pauses the runs. The test checks that no order intents or submissions were created.

```sh
QT_QPA_PLATFORM=cocoa NSL_UI_STEP_MS=1200 .venv/bin/python -m unittest discover -s tests -p 'test_desktop.py' -k observe_five -v
```

Initial expiration support is limited to metadata-listed 1–5 minute turbo durations and binary durations in 15-minute steps. Missing eligibility, currency precision, or expiration information blocks order preparation. Payouts use the product commission in broker initialization. Missing commissions may use an optional background lookup; unknown payouts do not delay eligibility or order preparation. The minimum order body was accepted for the verified practice Turbo order. Other accounts/products and real-money execution still require separate validation; extra quote/payout fields are not added speculatively.

The binary options controls follow [IQ Option's published binary trading flow](https://blog.iqoption.com/en/how-to-trade-binary-options-an-a-z-guide-from-iq-option/). This is a binary/turbo workspace, not full platform parity: Digital/Blitz products, strike-price selection, early selling, drawing tools, and the complete indicator library are not implemented. EURUSD candle transport passed authenticated read-only checks for all five supported timeframes; other instruments and closed-market history need separate validation. See [protocol notes](docs/protocol.md).

The approved practice verification used EURUSD, Higher/CALL, a one-minute expiry, and a 30 USD stake. The broker accepted and settled exactly one order as a draw: 30 USD returned, net profit 0 USD. Broker history matched the stake, direction, expiration, and quotes, and reopening the journal preserved its settled state. Private evidence is saved in the ignored `.runtime/practice-verification-result.json` and `.runtime/practice-verification.sqlite3`; the latter contains only the verified order. To inspect it in the desktop, use `.venv/bin/python -m nsl_iqoption.gui --journal .runtime/practice-verification.sqlite3`, then log in. No credentials are saved in either artifact.
