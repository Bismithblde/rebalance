#!/usr/bin/env python3
"""Preview or execute a percentage-based Robinhood Roth IRA rebalance."""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

CENT = Decimal("0.01")
PERCENT = Decimal(100)
TERMINAL_ORDER_STATES = {"cancelled", "canceled", "failed", "filled", "rejected"}
SUCCESS_ORDER_STATE = "filled"
REGULAR_MARKET = "XNAS"
BUY_PRICE_BUFFER_PERCENT = Decimal(5)


class RebalanceError(Exception):
    """Raised for input, account, or order errors."""


@dataclass(frozen=True)
class Position:
    ticker: str
    quantity: Decimal
    price: Decimal

    @property
    def value(self) -> Decimal:
        return self.quantity * self.price


@dataclass(frozen=True)
class Trade:
    ticker: str
    side: str
    amount: Decimal
    current_value: Decimal
    target_value: Decimal
    quantity: Decimal | None = None


@dataclass(frozen=True)
class Snapshot:
    equity: Decimal
    buying_power: Decimal
    positions: dict[str, Position]


@dataclass(frozen=True)
class OrderBatchResult:
    states: dict[str, str]
    pending: frozenset[str]

    @property
    def failed(self) -> dict[str, str]:
        return {
            order_id: state
            for order_id, state in self.states.items()
            if order_id not in self.pending and state != SUCCESS_ORDER_STATE
        }


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT)


def parse_decimal(value: str, label: str) -> Decimal:
    try:
        number = Decimal(value.strip().replace("$", "").replace(",", ""))
    except InvalidOperation as exc:
        raise RebalanceError(f"Invalid {label}: {value!r}") from exc
    if not number.is_finite():
        raise RebalanceError(f"Invalid {label}: {value!r}")
    return number


def normalize_ticker(value: str) -> str:
    ticker = value.strip().upper()
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
    if not ticker or any(character not in allowed for character in ticker):
        raise RebalanceError(f"Invalid ticker: {value!r}")
    return ticker


def argparse_decimal(value: str) -> Decimal:
    try:
        return parse_decimal(value, "decimal value")
    except RebalanceError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def argparse_ticker(value: str) -> str:
    try:
        return normalize_ticker(value)
    except RebalanceError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def validate_csv_row(
    row: dict[str | None, str | list[str] | None],
    expected: list[str],
    line_number: int,
    filename: Path,
) -> None:
    missing_value = any(
        not isinstance(row.get(field), str) or not str(row[field]).strip()
        for field in expected
    )
    if None in row or missing_value:
        raise RebalanceError(
            f"Malformed row {line_number} in {filename}. Expected exactly "
            f"{','.join(expected)}."
        )


def validate_targets(targets: dict[str, Decimal]) -> dict[str, Decimal]:
    if not targets:
        raise RebalanceError("At least one target is required.")
    for ticker, target in targets.items():
        if target < 0 or target > PERCENT:
            raise RebalanceError(
                f"{ticker} target must be between 0 and 100, received {target}."
            )
    total = sum(targets.values(), Decimal(0))
    if abs(total - PERCENT) > Decimal("0.001"):
        raise RebalanceError(f"Target percentages must total 100; received {total}.")
    return targets


def read_targets(path: Path) -> dict[str, Decimal]:
    if not path.is_file():
        raise RebalanceError(f"Target file does not exist: {path}")
    targets: dict[str, Decimal] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(
            row for row in handle if row.strip() and not row.lstrip().startswith("#")
        )
        expected = ["ticker", "target_percent"]
        if reader.fieldnames != expected:
            raise RebalanceError(
                "Target CSV header must be exactly: ticker,target_percent"
            )
        for line_number, row in enumerate(reader, start=2):
            validate_csv_row(row, expected, line_number, path)
            ticker = normalize_ticker(row["ticker"])
            if ticker in targets:
                raise RebalanceError(
                    f"Duplicate ticker {ticker} on line {line_number}."
                )
            targets[ticker] = parse_decimal(
                row["target_percent"], f"target percent on line {line_number}"
            )
    return validate_targets(targets)


def read_targets_interactively() -> dict[str, Decimal]:
    print("Enter one target per line as TICKER PERCENT. Press Enter when done.")
    targets: dict[str, Decimal] = {}
    while True:
        line = input("target> ").strip()
        if not line:
            break
        parts = line.replace(",", " ").split()
        if len(parts) != 2:
            raise RebalanceError("Each target must contain one ticker and one percent.")
        ticker = normalize_ticker(parts[0])
        if ticker in targets:
            raise RebalanceError(f"Duplicate ticker: {ticker}")
        targets[ticker] = parse_decimal(parts[1], f"target percent for {ticker}")
    return validate_targets(targets)


def read_offline_snapshot(path: Path) -> Snapshot:
    if not path.is_file():
        raise RebalanceError(f"Positions file does not exist: {path}")
    positions: dict[str, Position] = {}
    cash = Decimal(0)
    cash_seen = False
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(
            row for row in handle if row.strip() and not row.lstrip().startswith("#")
        )
        expected = ["ticker", "quantity", "price"]
        if reader.fieldnames != expected:
            raise RebalanceError(
                "Positions CSV header must be exactly: ticker,quantity,price"
            )
        for line_number, row in enumerate(reader, start=2):
            validate_csv_row(row, expected, line_number, path)
            ticker = normalize_ticker(row["ticker"])
            quantity = parse_decimal(row["quantity"], f"quantity on line {line_number}")
            price = parse_decimal(row["price"], f"price on line {line_number}")
            if quantity < 0 or price < 0:
                raise RebalanceError(f"Negative value on positions line {line_number}.")
            if ticker == "CASH":
                if cash_seen:
                    raise RebalanceError("CASH may appear only once in positions.csv.")
                cash_seen = True
                cash = quantity if price == 0 else quantity * price
                continue
            if ticker in positions:
                raise RebalanceError(f"Duplicate position: {ticker}")
            positions[ticker] = Position(ticker, quantity, price)
    equity = cash + sum((position.value for position in positions.values()), Decimal(0))
    if equity <= 0:
        raise RebalanceError("Portfolio equity must be greater than zero.")
    return Snapshot(equity=equity, buying_power=cash, positions=positions)


def apply_exclusions(snapshot: Snapshot, excluded: set[str]) -> Snapshot:
    if not excluded:
        return snapshot
    if "CASH" in excluded:
        raise RebalanceError("CASH cannot be excluded from the rebalance.")
    missing = excluded - set(snapshot.positions)
    if missing:
        tickers = ", ".join(sorted(missing))
        raise RebalanceError(
            f"Excluded ticker(s) are not held in the selected account: {tickers}."
        )
    excluded_value = sum(
        (snapshot.positions[ticker].value for ticker in excluded), Decimal(0)
    )
    rebalance_equity = snapshot.equity - excluded_value
    if rebalance_equity <= 0:
        raise RebalanceError(
            "Excluded holdings leave no positive equity available to rebalance."
        )
    return Snapshot(
        equity=rebalance_equity,
        buying_power=snapshot.buying_power,
        positions={
            ticker: position
            for ticker, position in snapshot.positions.items()
            if ticker not in excluded
        },
    )


def create_plan(
    snapshot: Snapshot,
    targets: dict[str, Decimal],
    minimum_trade: Decimal,
    drift_percent: Decimal,
    sides: set[str] | None = None,
) -> list[Trade]:
    threshold = max(minimum_trade, snapshot.equity * drift_percent / PERCENT)
    tickers = (set(snapshot.positions) | set(targets)) - {"CASH"}
    trades: list[Trade] = []
    for ticker in sorted(tickers):
        position = snapshot.positions.get(ticker)
        current_value = position.value if position else Decimal(0)
        target_value = snapshot.equity * targets.get(ticker, Decimal(0)) / PERCENT
        delta = target_value - current_value
        if abs(delta) < threshold:
            continue
        side = "BUY" if delta > 0 else "SELL"
        if sides is not None and side not in sides:
            continue
        amount = money(abs(delta))
        quantity = None
        if side == "SELL" and position is not None:
            closes_position = target_value <= threshold or amount >= money(
                position.value * Decimal("0.995")
            )
            if closes_position:
                amount = money(position.value)
                quantity = position.quantity
        if amount >= minimum_trade:
            trades.append(
                Trade(
                    ticker=ticker,
                    side=side,
                    amount=amount,
                    current_value=money(current_value),
                    target_value=money(target_value),
                    quantity=quantity,
                )
            )
    return sorted(trades, key=lambda trade: (trade.side != "SELL", trade.ticker))


def print_plan(
    snapshot: Snapshot,
    targets: dict[str, Decimal],
    trades: Iterable[Trade],
    excluded: set[str] | None = None,
) -> None:
    trade_list = list(trades)
    print(f"\nRebalance equity: ${money(snapshot.equity):,.2f}")
    if excluded:
        print(f"Excluded holdings (untouched): {', '.join(sorted(excluded))}")
    print(f"Reported buying power: ${money(snapshot.buying_power):,.2f}")
    target_cash = snapshot.equity * targets.get("CASH", Decimal(0)) / PERCENT
    print(f"Target cash: ${money(target_cash):,.2f}")
    if not trade_list:
        print("\nNo trades exceed the configured threshold.")
        return
    print("\nSIDE  TICKER       EST. DOLLARS     CURRENT      TARGET")
    print("----  ----------  -------------  ----------  ----------")
    for trade in trade_list:
        print(
            f"{trade.side:<4}  {trade.ticker:<10}  ${trade.amount:>11,.2f}  "
            f"${trade.current_value:>8,.2f}  ${trade.target_value:>8,.2f}"
        )


def print_remaining_underweights(
    snapshot: Snapshot,
    targets: dict[str, Decimal],
    minimum_trade: Decimal,
    drift_percent: Decimal,
) -> None:
    remaining = create_plan(
        snapshot,
        targets,
        minimum_trade,
        drift_percent,
        sides={"BUY"},
    )
    if not remaining:
        print(
            "Buy verification complete. No remaining underweights exceed the "
            "configured threshold."
        )
        return
    print("\nRemaining underweights after completed buy orders:")
    print("TICKER       EST. DOLLARS     CURRENT      TARGET")
    print("----------  -------------  ----------  ----------")
    for trade in remaining:
        print(
            f"{trade.ticker:<10}  ${trade.amount:>11,.2f}  "
            f"${trade.current_value:>8,.2f}  ${trade.target_value:>8,.2f}"
        )


class RobinhoodBroker:
    rh: Any

    def __init__(self, account_number: str) -> None:
        try:
            from robin_stocks import robinhood
        except ImportError as exc:
            raise RebalanceError(
                "Live mode requires robin_stocks 3.4.0. Install it with: "
                "python -m pip install robin_stocks==3.4.0"
            ) from exc
        self.rh = robinhood
        self.account_number = account_number.strip()
        if not self.account_number:
            raise RebalanceError("A Roth IRA account number is required in live mode.")

    def login(self) -> None:
        username = os.getenv("ROBINHOOD_USERNAME") or input("Robinhood email: ").strip()
        password = os.getenv("ROBINHOOD_PASSWORD") or getpass.getpass(
            "Robinhood password: "
        )
        mfa_code = os.getenv("ROBINHOOD_MFA_CODE") or None
        result = self.rh.login(
            username=username,
            password=password,
            mfa_code=mfa_code,
            expiresIn=86400,
            store_session=True,
        )
        if not isinstance(result, dict) or not result.get("access_token"):
            raise RebalanceError(
                "Robinhood login did not return an authenticated session."
            )
        profile = self.rh.profiles.load_account_profile(
            account_number=self.account_number
        )
        returned_number = str(profile.get("account_number", ""))
        if returned_number != self.account_number:
            raise RebalanceError(
                "Robinhood did not return the explicitly selected account. "
                "No orders sent."
            )

    def logout(self) -> None:
        try:
            self.rh.logout()
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: Robinhood logout failed: {exc}", file=sys.stderr)

    def ensure_no_open_orders(self) -> None:
        open_orders = self.rh.orders.get_all_open_stock_orders(
            account_number=self.account_number
        )
        if open_orders:
            raise RebalanceError(
                f"The selected account has {len(open_orders)} open stock order(s). "
                "Resolve them before rebalancing."
            )

    def ensure_no_options(self) -> None:
        option_positions = self.rh.options.get_open_option_positions(
            account_number=self.account_number
        )
        if option_positions:
            raise RebalanceError(
                "The selected account contains open option positions, which "
                "this script does not include in allocation math."
            )

    def ensure_regular_market_open(self, now: datetime | None = None) -> None:
        try:
            hours = self.rh.markets.get_market_today_hours(REGULAR_MARKET)
        except Exception as exc:
            raise RebalanceError(
                "Could not verify regular US market hours. No orders sent."
            ) from exc
        if not isinstance(hours, dict):
            raise RebalanceError(
                "Could not verify regular US market hours. No orders sent."
            )
        if hours.get("is_open") is not True:
            raise RebalanceError(
                "The regular US market is closed. Execution is disabled to avoid "
                "queuing orders for a later session. Rerun during regular market "
                "hours."
            )
        try:
            opens_at = datetime.fromisoformat(
                str(hours["opens_at"]).replace("Z", "+00:00")
            )
            closes_at = datetime.fromisoformat(
                str(hours["closes_at"]).replace("Z", "+00:00")
            )
        except (KeyError, ValueError) as exc:
            raise RebalanceError(
                "Could not verify regular US market hours. No orders sent."
            ) from exc
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        if not opens_at <= current_time < closes_at:
            raise RebalanceError(
                "The regular US market is closed. Execution is disabled to avoid "
                "queuing orders for a later session. Rerun during regular market "
                "hours."
            )

    def snapshot(self) -> Snapshot:
        raw_positions = self.rh.account.get_open_stock_positions(
            account_number=self.account_number
        )
        positions: dict[str, Position] = {}
        for raw_position in raw_positions:
            quantity = parse_decimal(str(raw_position.get("quantity", "0")), "quantity")
            if quantity <= 0:
                continue
            instrument_url = raw_position.get("instrument")
            ticker = normalize_ticker(self.rh.stocks.get_symbol_by_url(instrument_url))
            price_result = self.rh.stocks.get_latest_price(
                ticker, includeExtendedHours=True
            )
            if not price_result or price_result[0] is None:
                raise RebalanceError(f"Could not obtain a current price for {ticker}.")
            price = parse_decimal(str(price_result[0]), f"price for {ticker}")
            positions[ticker] = Position(ticker, quantity, price)

        equity_raw = self.rh.profiles.load_portfolio_profile(
            account_number=self.account_number, info="equity"
        )
        buying_power_raw = self.rh.profiles.load_account_profile(
            account_number=self.account_number, info="buying_power"
        )
        equity = parse_decimal(str(equity_raw), "portfolio equity")
        buying_power = parse_decimal(str(buying_power_raw), "buying power")
        if equity <= 0:
            raise RebalanceError("Robinhood reported portfolio equity of zero or less.")
        return Snapshot(equity, buying_power, positions)

    def submit_sell(self, trade: Trade) -> str:
        if trade.quantity is not None:
            response = self.rh.orders.order_sell_fractional_by_quantity(
                trade.ticker,
                float(trade.quantity),
                account_number=self.account_number,
                timeInForce="gfd",
                extendedHours=False,
            )
        else:
            response = self.rh.orders.order_sell_fractional_by_price(
                trade.ticker,
                float(trade.amount),
                account_number=self.account_number,
                timeInForce="gfd",
                extendedHours=False,
            )
        return self._order_id(response, trade)

    def submit_buy(self, trade: Trade, amount: Decimal) -> str:
        response = self.rh.orders.order_buy_fractional_by_price(
            trade.ticker,
            float(amount),
            account_number=self.account_number,
            timeInForce="gfd",
            extendedHours=False,
        )
        return self._order_id(response, trade)

    @staticmethod
    def _order_id(response: Any, trade: Trade) -> str:
        if not isinstance(response, dict) or not response.get("id"):
            raise RebalanceError(
                f"Robinhood did not accept the {trade.side} order for {trade.ticker}: "
                f"{response!r}"
            )
        return str(response["id"])

    def wait_for_orders(
        self, order_ids: list[str], timeout_seconds: int
    ) -> OrderBatchResult:
        deadline = time.monotonic() + timeout_seconds
        remaining = set(order_ids)
        states = dict.fromkeys(order_ids, "unknown")
        while remaining and time.monotonic() < deadline:
            for order_id in list(remaining):
                order = self.rh.orders.get_stock_order_info(order_id)
                state = str(order.get("state", "unknown")).lower()
                states[order_id] = state
                if state in TERMINAL_ORDER_STATES:
                    remaining.remove(order_id)
            if remaining:
                time.sleep(5)
        return OrderBatchResult(states=states, pending=frozenset(remaining))


def order_batch_error(result: OrderBatchResult, side: str) -> RebalanceError | None:
    label = side.lower()
    problems: list[str] = []
    if result.failed:
        details = ", ".join(
            f"{order_id}: {state}" for order_id, state in result.failed.items()
        )
        problems.append(f"did not fill ({details})")
    if result.pending:
        order_ids = ", ".join(sorted(result.pending))
        problems.append(f"are still open after the timeout ({order_ids})")
    if problems:
        details = "; others ".join(problems)
        return RebalanceError(
            f"One or more {label} orders {details}. Check Robinhood History and do "
            "not rerun while any orders remain open."
        )
    return None


def cap_buy_amounts(
    trades: list[Trade],
    snapshot: Snapshot,
    cash_percent: Decimal,
    minimum_trade: Decimal,
) -> list[tuple[Trade, Decimal]]:
    requested = sum((trade.amount for trade in trades), Decimal(0))
    target_cash = snapshot.equity * cash_percent / PERCENT
    spendable = max(Decimal(0), snapshot.buying_power - target_cash)
    if requested <= 0 or spendable <= 0:
        return []
    price_buffer_multiplier = Decimal(1) + BUY_PRICE_BUFFER_PERCENT / PERCENT
    safely_orderable = spendable / price_buffer_multiplier
    scale = min(Decimal(1), safely_orderable / requested)
    result: list[tuple[Trade, Decimal]] = []
    for trade in trades:
        amount = (trade.amount * scale).quantize(CENT, rounding=ROUND_DOWN)
        if amount >= minimum_trade:
            result.append((trade, amount))
    return result


def create_funded_preview_plan(
    snapshot: Snapshot,
    targets: dict[str, Decimal],
    minimum_trade: Decimal,
    drift_percent: Decimal,
) -> list[Trade]:
    raw_plan = create_plan(snapshot, targets, minimum_trade, drift_percent)
    sell_trades = [trade for trade in raw_plan if trade.side == "SELL"]
    buy_trades = [trade for trade in raw_plan if trade.side == "BUY"]
    projected_buying_power = snapshot.buying_power + sum(
        (trade.amount for trade in sell_trades), Decimal(0)
    )
    projected_snapshot = Snapshot(
        equity=snapshot.equity,
        buying_power=projected_buying_power,
        positions=snapshot.positions,
    )
    capped_buys = cap_buy_amounts(
        buy_trades,
        projected_snapshot,
        targets.get("CASH", Decimal(0)),
        minimum_trade,
    )
    funded_buys = [
        Trade(
            ticker=trade.ticker,
            side=trade.side,
            amount=amount,
            current_value=trade.current_value,
            target_value=trade.target_value,
            quantity=trade.quantity,
        )
        for trade, amount in capped_buys
    ]
    return sell_trades + funded_buys


def execute_rebalance(
    broker: RobinhoodBroker,
    targets: dict[str, Decimal],
    minimum_trade: Decimal,
    drift_percent: Decimal,
    sell_timeout: int,
    excluded: set[str],
    buy_timeout: int = 300,
) -> None:
    initial_snapshot = apply_exclusions(broker.snapshot(), excluded)
    raw_initial_plan = create_plan(
        initial_snapshot, targets, minimum_trade, drift_percent
    )
    preview_plan = create_funded_preview_plan(
        initial_snapshot, targets, minimum_trade, drift_percent
    )
    print_plan(initial_snapshot, targets, preview_plan, excluded)
    if not preview_plan:
        return

    broker.ensure_regular_market_open()

    suffix = broker.account_number[-4:]
    expected = f"EXECUTE {suffix}"
    confirmation = input(
        f"\nType {expected} to place these orders in the selected Roth IRA: "
    ).strip()
    if confirmation != expected:
        raise RebalanceError("Confirmation did not match. No orders sent.")

    sell_trades = [trade for trade in raw_initial_plan if trade.side == "SELL"]
    if sell_trades:
        sell_ids: list[str] = []
        sell_submission_error: Exception | None = None
        try:
            for trade in sell_trades:
                order_id = broker.submit_sell(trade)
                sell_ids.append(order_id)
                print(f"Accepted SELL {trade.ticker}: order {order_id}")
        except Exception as exc:  # noqa: BLE001
            sell_submission_error = exc
        if sell_ids:
            print(f"Waiting for {len(sell_ids)} accepted sell order(s) to fill.")
            sell_result = broker.wait_for_orders(sell_ids, sell_timeout)
            sell_error = order_batch_error(sell_result, "SELL")
            if sell_error:
                raise sell_error
            print(f"Verified {len(sell_ids)} sell order(s) filled.")
        if sell_submission_error:
            if not sell_ids:
                raise RebalanceError(
                    "No sell orders were accepted. The first submission was rejected "
                    "or the API failed."
                ) from sell_submission_error
            raise RebalanceError(
                "Sell submission stopped after an order was rejected or the API "
                "failed. Previously accepted sells were monitored. Rerun from a "
                "fresh account snapshot."
            ) from sell_submission_error

    refreshed = apply_exclusions(broker.snapshot(), excluded)
    buy_trades = create_plan(
        refreshed,
        targets,
        minimum_trade,
        drift_percent,
        sides={"BUY"},
    )
    capped_buys = cap_buy_amounts(
        buy_trades,
        refreshed,
        targets.get("CASH", Decimal(0)),
        minimum_trade,
    )
    if not capped_buys:
        print("No funded buy orders remain after refreshing the account.")
        return
    broker.ensure_regular_market_open()
    buy_ids: list[str] = []
    buy_submission_error: Exception | None = None
    try:
        for trade, amount in capped_buys:
            order_id = broker.submit_buy(trade, amount)
            buy_ids.append(order_id)
            print(f"Accepted BUY {trade.ticker}: ${amount:,.2f} | order {order_id}")
    except Exception as exc:  # noqa: BLE001
        buy_submission_error = exc

    buy_result: OrderBatchResult | None = None
    if buy_ids:
        print(f"Waiting for {len(buy_ids)} accepted buy order(s) to fill.")
        buy_result = broker.wait_for_orders(buy_ids, buy_timeout)
        buy_error = order_batch_error(buy_result, "BUY")
        if not buy_result.pending:
            final_snapshot = apply_exclusions(broker.snapshot(), excluded)
            print_remaining_underweights(
                final_snapshot,
                targets,
                minimum_trade,
                drift_percent,
            )
        if buy_error:
            raise buy_error
        print(f"Verified {len(buy_ids)} buy order(s) filled.")

    if buy_submission_error:
        if not buy_ids:
            raise RebalanceError(
                "No buy orders were accepted. The first submission was rejected or "
                "the API failed."
            ) from buy_submission_error
        raise RebalanceError(
            "Buy submission stopped after an order was rejected or the API failed. "
            "Previously accepted buys were monitored and remaining underweights "
            "were recalculated."
        ) from buy_submission_error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Preview or execute a percentage-based Roth IRA rebalance."
    )
    parser.add_argument(
        "targets",
        nargs="?",
        type=Path,
        help="CSV with ticker,target_percent. Omit for interactive target entry.",
    )
    parser.add_argument(
        "--positions",
        type=Path,
        help="Offline positions CSV with ticker,quantity,price. Produces a plan only.",
    )
    parser.add_argument(
        "--account-number",
        default=os.getenv("ROBINHOOD_ACCOUNT_NUMBER"),
        help="Exact Roth IRA account number. Can use ROBINHOOD_ACCOUNT_NUMBER.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Place live orders after preview and typed confirmation.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        type=argparse_ticker,
        metavar="TICKER",
        help=(
            "Leave a held ticker untouched and exclude its value from allocation math. "
            "Repeat for multiple tickers."
        ),
    )
    parser.add_argument(
        "--minimum-trade",
        type=argparse_decimal,
        default=Decimal("1.00"),
        help="Ignore trades below this dollar amount (default: 1.00).",
    )
    parser.add_argument(
        "--drift-percent",
        type=argparse_decimal,
        default=Decimal("0.10"),
        help="Ignore per-ticker drift below this portfolio percent (default: 0.10).",
    )
    parser.add_argument(
        "--sell-timeout",
        type=int,
        default=600,
        help="Seconds to wait for sell fills before stopping (default: 600).",
    )
    parser.add_argument(
        "--buy-timeout",
        type=int,
        default=300,
        help="Seconds to wait for buy fills before stopping (default: 300).",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.minimum_trade < CENT:
            raise RebalanceError("--minimum-trade must be at least 0.01.")
        if args.drift_percent < 0:
            raise RebalanceError("--drift-percent cannot be negative.")
        if args.sell_timeout < 1:
            raise RebalanceError("--sell-timeout must be positive.")
        if args.buy_timeout < 1:
            raise RebalanceError("--buy-timeout must be positive.")

        targets = (
            read_targets(args.targets) if args.targets else read_targets_interactively()
        )
        excluded = set(args.exclude)
        conflicting = excluded & set(targets)
        if conflicting:
            tickers = ", ".join(sorted(conflicting))
            raise RebalanceError(
                f"Ticker(s) cannot be both targeted and excluded: {tickers}."
            )
        if args.positions:
            if args.execute:
                raise RebalanceError(
                    "--positions is offline plan mode and cannot execute."
                )
            snapshot = apply_exclusions(read_offline_snapshot(args.positions), excluded)
            plan = create_funded_preview_plan(
                snapshot, targets, args.minimum_trade, args.drift_percent
            )
            print_plan(snapshot, targets, plan, excluded)
            return 0

        if not args.account_number:
            raise RebalanceError(
                "Live mode requires --account-number or ROBINHOOD_ACCOUNT_NUMBER."
            )
        broker = RobinhoodBroker(args.account_number)
        try:
            broker.login()
            broker.ensure_no_open_orders()
            broker.ensure_no_options()
            if args.execute:
                execute_rebalance(
                    broker,
                    targets,
                    args.minimum_trade,
                    args.drift_percent,
                    args.sell_timeout,
                    excluded,
                    args.buy_timeout,
                )
            else:
                snapshot = apply_exclusions(broker.snapshot(), excluded)
                plan = create_funded_preview_plan(
                    snapshot, targets, args.minimum_trade, args.drift_percent
                )
                print_plan(snapshot, targets, plan, excluded)
                print("\nPreview only. Add --execute to enable live orders.")
        finally:
            broker.logout()
        return 0
    except (RebalanceError, KeyboardInterrupt) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"Unexpected error: {exc}", file=sys.stderr)
        print(
            "The operation stopped. If execution was enabled, check Robinhood "
            "History for accepted or pending orders before rerunning.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
