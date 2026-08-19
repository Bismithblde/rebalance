# Roth IRA Rebalancer

A small command-line tool that previews and optionally executes percentage-based
rebalances for one explicitly selected Robinhood Roth IRA.

## Why I built it

Portfolio autopilot products charge for automation that can be expressed as a list
of target percentages. I wanted a transparent workflow I could control myself:
turn allocation updates into a CSV, inspect the exact trades, and execute only after
an account-specific confirmation.

This tool is deliberately not a background trading bot. Every run starts from a
fresh account snapshot and makes the proposed actions visible first.

## Architecture

```mermaid
flowchart LR
    A[Allocation photos] --> B[User or AI agent]
    F[format.md] --> B
    B --> C[targets.csv]
    C --> D[Rebalance planner]
    E[Robinhood Roth snapshot] --> D
    X[--exclude VOO] --> D
    D --> P[Preview trades]
    P --> Q{--execute?}
    Q -- No --> Z[Stop safely]
    Q -- Yes --> S[Safety checks and confirmation]
    S --> L[Submit sells]
    L --> W[Wait for fills]
    W --> R[Refresh account]
    R --> U[Submit and verify funded buys]
```

## Safety defaults

- Preview only unless `--execute` is supplied.
- Verifies the exact account number after login.
- Refuses accounts with open stock orders or open options.
- Refuses live execution outside regular US market hours.
- Requires `EXECUTE` plus the account-number suffix before placing orders.
- Sells first, waits for fills, refreshes the account, then calculates buys.
- Caps buys to available buying power while preserving target cash.
- Prints every accepted order ID immediately and verifies its final state.
- Reserves Robinhood's 5% buy-price collar when buying power is tight.
- Supports repeatable exclusions such as `--exclude VOO`.

Important: a held ticker missing from `targets.csv` is treated as a 0% target and
may be sold completely. Use `--exclude` when a holding must remain untouched.

## Install

Python 3.10 or newer is required.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Optional environment variables:

```powershell
$env:ROBINHOOD_USERNAME = "you@example.com"
$env:ROBINHOOD_PASSWORD = "your-password"
$env:ROBINHOOD_ACCOUNT_NUMBER = "your-roth-account-number"
```

`ROBINHOOD_MFA_CODE` may contain a current MFA code. Otherwise, `robin-stocks`
may start Robinhood's interactive verification flow. Never commit credentials,
account numbers, `.env` files, pickles, or the `.tokens` session directory.

## Create targets from screenshots

[format.md](format.md) is the complete CSV contract. Pass it to your agent along
with allocation screenshots and this instruction:

```text
Read format.md and create targets.csv from these screenshots. Process updates from
oldest to newest, with later values overriding earlier values for the same ticker.
Use the percentage after an arrow. Do not guess missing values. The final total,
including CASH, must equal 100%. Ask me about any ambiguity and list holdings that
should be passed separately with --exclude.
```

Always inspect the generated CSV. A valid file looks like:

```csv
ticker,target_percent
VTI,70
VXUS,25
CASH,5
```

## Preview and execute

Preview a live account without placing orders:

```powershell
.\.venv\Scripts\python.exe rebalance_roth.py targets.csv `
  --account-number YOUR_ACCOUNT_NUMBER `
  --exclude VOO
```

Execute the reviewed plan during regular market hours:

```powershell
.\.venv\Scripts\python.exe rebalance_roth.py targets.csv `
  --account-number YOUR_ACCOUNT_NUMBER `
  --exclude VOO `
  --execute
```

An excluded holding is not traded, and its value is removed from the equity used
for all target calculations. The CSV still totals 100% for the remaining managed
portion.

Useful controls:

```text
--minimum-trade 1.00   Ignore smaller dollar trades
--drift-percent 0.10  Ignore smaller portfolio-percentage drift
--sell-timeout 600    Stop waiting after this many seconds
--buy-timeout 300     Stop waiting for buy fills after this many seconds
--exclude TICKER      Leave a held ticker untouched; repeat as needed
```

## Offline planning

Test the calculation without a Robinhood login:

```csv
ticker,quantity,price
VTI,10,250
VXUS,5,70
CASH,500,0
```

```powershell
.\.venv\Scripts\python.exe rebalance_roth.py targets.csv `
  --positions positions.csv
```

Offline mode cannot execute orders.

## If a run is interrupted

`Ctrl+C` stops the script but does not cancel accepted orders. Check Robinhood
History, wait until every order is filled, canceled, or rejected, then rerun the
same command. Never rerun while orders remain pending. A fresh run recalculates from
the actual account state.

## Verify the project

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\ruff.exe check rebalance_roth.py test_rebalance_roth.py
.\.venv\Scripts\pyright.exe --pythonpath .\.venv\Scripts\python.exe `
  rebalance_roth.py test_rebalance_roth.py
.\.venv\Scripts\pip-audit.exe -r requirements.txt
```

## Disclaimer

This project uses the unofficial `robin-stocks` library and is not affiliated with
Robinhood. Robinhood can change private API behavior without notice. Market orders
do not guarantee a price, and errors can occur after some orders have already been
accepted. Review the preview and Robinhood History. This tool does not provide
investment, tax, or legal advice.
