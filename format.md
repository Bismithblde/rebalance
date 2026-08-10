# Target Allocation CSV Format

This document is the source of truth for creating a target allocation file for
`rebalance_roth.py`. It is designed to be shared with a person or an AI agent along
with written allocation changes or screenshots.

## Required schema

The file must be a UTF-8 CSV with exactly these two columns in this order:

```csv
ticker,target_percent
```

Each following row contains one ticker and its desired percentage of rebalance
equity:

```csv
ticker,target_percent
VTI,70
VXUS,25
CASH,5
```

## Rules

1. The header must be exactly `ticker,target_percent`.
2. Tickers are case-insensitive when read and are normalized to uppercase.
3. A ticker may contain letters, digits, `.`, or `-` only.
4. Each ticker may appear once.
5. `target_percent` must be a finite number from 0 through 100.
6. Do not include `%`, currency symbols, formulas, or explanatory text in a value.
7. All target percentages must total 100. `99.5` or `100.0` are valid individual
   values, but the final sum must be 100.
8. `CASH` is optional. When omitted, its target is 0%.
9. Blank lines and lines whose first non-space character is `#` are ignored.
10. Missing cells, additional columns, duplicate tickers, and malformed rows are
    rejected.

## Critical holding behavior

A held ticker that is absent from this CSV receives a 0% target and may be sold in
full.

To leave a holding untouched, keep it out of the CSV and pass it separately:

```powershell
--exclude VOO
```

An excluded ticker must currently be held and cannot also have a target row. The
CSV must still total 100%. Its percentages apply to rebalance equity after the
excluded holding's value is removed.

## Converting screenshots into a CSV

When allocation information is split across screenshots or updates:

1. Establish the chronological order.
2. Start with the earliest complete allocation or known baseline.
3. Apply later screenshots in order.
4. A later percentage for the same ticker overrides an earlier percentage.
5. A ticker shown as unchanged keeps the percentage displayed in that later update.
6. Read the value after an arrow as the new target. For example, `3.3% -> 7%`
   produces `7`.
7. Do not treat a prior percentage shown before an arrow as the target.
8. Do not infer a missing ticker, missing decimal, or unshown cash value merely to
   force the total to 100.
9. Recalculate the total after transcription.
10. Ask the user to resolve any ambiguity before producing an executable file.

Recommended agent instruction:

```text
Use format.md as the strict output specification. Read the attached allocation
screenshots from oldest to newest and create targets.csv. Later screenshots
override earlier percentages for the same ticker. Use the percentage after an
arrow. Preserve percentages explicitly labeled unchanged. Do not guess missing
values or silently normalize the numbers. The CSV must total exactly 100%,
including CASH. If it does not, explain what is missing and ask me before creating
the final CSV. Keep excluded holdings out of the CSV and tell me which --exclude
flags to use. After creating the file, show the calculated total and a concise list
of every override you applied.
```

## Validation checklist

Before using a generated CSV, verify:

- Every screenshot ticker is transcribed correctly.
- Decimal values and arrow directions are correct.
- Later updates override earlier ones.
- Every intended unchanged position is included.
- The total is exactly 100%.
- `CASH` matches the intended reserve.
- Every held but untargeted ticker is intentionally being sold or explicitly passed
  with `--exclude`.
- No excluded ticker appears in the CSV.

Preview the result without `--execute` before placing any orders.

## Offline positions CSV

Offline planning uses a different, exact schema:

```csv
ticker,quantity,price
VTI,10,250
VXUS,5,70
CASH,500,0
```

The target CSV and positions CSV are not interchangeable. For a `CASH` row with a
price of 0, `quantity` is treated as the dollar cash balance.
