import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from rebalance_roth import (
    OrderBatchResult,
    Position,
    RebalanceError,
    RobinhoodBroker,
    Snapshot,
    Trade,
    apply_exclusions,
    build_parser,
    cap_buy_amounts,
    create_plan,
    execute_rebalance,
    order_batch_error,
    read_offline_snapshot,
    read_targets,
)


class RobinhoodBrokerLoginTests(unittest.TestCase):
    def make_broker(self, returned_account_number="R123"):
        robinhood = SimpleNamespace(
            login=Mock(return_value={"access_token": "test-token"}),
            profiles=SimpleNamespace(
                load_account_profile=Mock(
                    return_value={"account_number": returned_account_number}
                )
            ),
        )
        broker = RobinhoodBroker.__new__(RobinhoodBroker)
        broker.rh = robinhood
        broker.account_number = "R123"
        return broker, robinhood

    @patch.dict(
        os.environ,
        {
            "ROBINHOOD_USERNAME": "person@example.com",
            "ROBINHOOD_PASSWORD": "secret",
            "ROBINHOOD_MFA_CODE": "123456",
        },
        clear=True,
    )
    def test_login_uses_supported_robin_stocks_arguments(self):
        broker, robinhood = self.make_broker()

        broker.login()

        robinhood.login.assert_called_once_with(
            username="person@example.com",
            password="secret",
            mfa_code="123456",
            expiresIn=86400,
            store_session=True,
        )
        robinhood.profiles.load_account_profile.assert_called_once_with(
            account_number="R123"
        )

    @patch.dict(
        os.environ,
        {
            "ROBINHOOD_USERNAME": "person@example.com",
            "ROBINHOOD_PASSWORD": "secret",
        },
        clear=True,
    )
    def test_login_rejects_a_different_returned_account(self):
        broker, _ = self.make_broker(returned_account_number="R999")

        with self.assertRaisesRegex(RebalanceError, "explicitly selected account"):
            broker.login()


class ExclusionTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = Snapshot(
            equity=Decimal(1000),
            buying_power=Decimal(0),
            positions={
                "VOO": Position("VOO", Decimal(2), Decimal(100)),
                "SGOV": Position("SGOV", Decimal(8), Decimal(100)),
            },
        )

    def test_exclusion_removes_holding_and_value_from_allocation_math(self):
        adjusted = apply_exclusions(self.snapshot, {"VOO"})

        self.assertEqual(adjusted.equity, Decimal(800))
        self.assertNotIn("VOO", adjusted.positions)
        plan = create_plan(
            adjusted,
            {"SGOV": Decimal(100)},
            minimum_trade=Decimal(1),
            drift_percent=Decimal(0),
        )
        self.assertEqual(plan, [])

    def test_exclusion_must_be_a_held_ticker(self):
        with self.assertRaisesRegex(RebalanceError, "not held"):
            apply_exclusions(self.snapshot, {"VXUS"})

    def test_exclude_option_is_repeatable_and_normalized(self):
        args = build_parser().parse_args(
            ["targets.csv", "--exclude", "voo", "--exclude", "vxus"]
        )

        self.assertEqual(args.exclude, ["VOO", "VXUS"])


class CsvValidationTests(unittest.TestCase):
    def write_csv(self, content):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        path = Path(temporary_directory.name) / "input.csv"
        path.write_text(content, encoding="utf-8")
        return path

    def test_target_row_with_missing_value_has_a_friendly_error(self):
        path = self.write_csv("ticker,target_percent\nVOO\n")

        with self.assertRaisesRegex(RebalanceError, "Malformed row 2"):
            read_targets(path)

    def test_target_row_with_extra_value_has_a_friendly_error(self):
        path = self.write_csv("ticker,target_percent\nVOO,100,extra\n")

        with self.assertRaisesRegex(RebalanceError, "Malformed row 2"):
            read_targets(path)

    def test_position_row_with_missing_value_has_a_friendly_error(self):
        path = self.write_csv("ticker,quantity,price\nVOO,2\n")

        with self.assertRaisesRegex(RebalanceError, "Malformed row 2"):
            read_offline_snapshot(path)


class ArgumentValidationTests(unittest.TestCase):
    def test_non_finite_decimal_is_an_argparse_error(self):
        parser = build_parser()

        with self.assertRaises(SystemExit) as raised:
            parser.parse_args(["targets.csv", "--minimum-trade", "NaN"])

        self.assertEqual(raised.exception.code, 2)

    def test_invalid_excluded_ticker_is_an_argparse_error(self):
        parser = build_parser()

        with self.assertRaises(SystemExit) as raised:
            parser.parse_args(["targets.csv", "--exclude", "BAD TICKER"])

        self.assertEqual(raised.exception.code, 2)


class ExecutionSafetyTests(unittest.TestCase):
    def make_market_broker(self, hours):
        broker = RobinhoodBroker.__new__(RobinhoodBroker)
        broker.rh = SimpleNamespace(
            markets=SimpleNamespace(get_market_today_hours=Mock(return_value=hours))
        )
        broker.account_number = "R123"
        return broker

    def test_regular_market_hours_are_accepted(self):
        broker = self.make_market_broker(
            {
                "is_open": True,
                "opens_at": "2026-08-10T13:30:00Z",
                "closes_at": "2026-08-10T20:00:00Z",
            }
        )

        broker.ensure_regular_market_open(
            datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
        )

    def test_after_hours_execution_is_rejected(self):
        broker = self.make_market_broker(
            {
                "is_open": True,
                "opens_at": "2026-08-10T13:30:00Z",
                "closes_at": "2026-08-10T20:00:00Z",
            }
        )

        with self.assertRaisesRegex(RebalanceError, "market is closed"):
            broker.ensure_regular_market_open(
                datetime(2026, 8, 10, 22, 8, tzinfo=timezone.utc)
            )

    def test_closed_trading_day_is_rejected(self):
        broker = self.make_market_broker(
            {
                "is_open": False,
                "opens_at": None,
                "closes_at": None,
            }
        )

        with self.assertRaisesRegex(RebalanceError, "market is closed"):
            broker.ensure_regular_market_open(
                datetime(2026, 8, 9, 14, 0, tzinfo=timezone.utc)
            )

    @patch("builtins.input", return_value="EXECUTE R123")
    def test_accepted_sell_is_monitored_before_later_submission_fails(self, _):
        snapshot = Snapshot(
            equity=Decimal(100),
            buying_power=Decimal(0),
            positions={
                "AAA": Position("AAA", Decimal(1), Decimal(50)),
                "BBB": Position("BBB", Decimal(1), Decimal(50)),
            },
        )
        wait_for_orders = Mock(
            return_value=OrderBatchResult(
                states={"order-a": "filled"}, pending=frozenset()
            )
        )
        broker = cast(
            RobinhoodBroker,
            SimpleNamespace(
                account_number="R123",
                snapshot=Mock(return_value=snapshot),
                ensure_regular_market_open=Mock(),
                submit_sell=Mock(side_effect=["order-a", RuntimeError("rejected")]),
                wait_for_orders=wait_for_orders,
            ),
        )
        output = io.StringIO()

        with (
            redirect_stdout(output),
            self.assertRaisesRegex(RebalanceError, "Sell submission stopped"),
        ):
            execute_rebalance(
                broker,
                {"CCC": Decimal(100)},
                minimum_trade=Decimal(1),
                drift_percent=Decimal(0),
                sell_timeout=10,
                excluded=set(),
            )

        self.assertIn("Accepted SELL AAA: order order-a", output.getvalue())
        self.assertIn("Verified 1 sell order(s) filled", output.getvalue())
        wait_for_orders.assert_called_once_with(["order-a"], 10)


class BuyFundingTests(unittest.TestCase):
    def make_buy(self, amount=Decimal(100)):
        return Trade(
            ticker="AAA",
            side="BUY",
            amount=amount,
            current_value=Decimal(0),
            target_value=amount,
        )

    def test_full_buy_is_preserved_when_collar_has_headroom(self):
        result = cap_buy_amounts(
            [self.make_buy()],
            Snapshot(Decimal(110), Decimal(110), {}),
            cash_percent=Decimal(0),
            minimum_trade=Decimal(1),
        )

        self.assertEqual(result[0][1], Decimal("100.00"))

    def test_buy_is_scaled_when_five_percent_collar_needs_headroom(self):
        result = cap_buy_amounts(
            [self.make_buy()],
            Snapshot(Decimal(100), Decimal(100), {}),
            cash_percent=Decimal(0),
            minimum_trade=Decimal(1),
        )

        self.assertEqual(result[0][1], Decimal("95.23"))
        self.assertLessEqual(result[0][1] * Decimal("1.05"), Decimal(100))

    def test_price_collar_reserve_does_not_consume_target_cash(self):
        result = cap_buy_amounts(
            [self.make_buy()],
            Snapshot(Decimal(100), Decimal(105), {}),
            cash_percent=Decimal(5),
            minimum_trade=Decimal(1),
        )

        self.assertEqual(result[0][1], Decimal("95.23"))
        worst_case_cash = Decimal(105) - result[0][1] * Decimal("1.05")
        self.assertGreaterEqual(worst_case_cash, Decimal(5))


class OrderMonitoringTests(unittest.TestCase):
    def make_broker(self, responses):
        broker = RobinhoodBroker.__new__(RobinhoodBroker)
        broker.rh = SimpleNamespace(
            orders=SimpleNamespace(get_stock_order_info=Mock(side_effect=responses))
        )
        broker.account_number = "R123"
        return broker

    @patch("rebalance_roth.time.sleep")
    @patch("rebalance_roth.time.monotonic", side_effect=[0, 0, 1])
    def test_wait_tracks_buy_until_filled(self, _, __):
        broker = self.make_broker([{"state": "queued"}, {"state": "filled"}])

        result = broker.wait_for_orders(["buy-a"], timeout_seconds=10)

        self.assertEqual(result.states, {"buy-a": "filled"})
        self.assertEqual(result.pending, frozenset())
        self.assertIsNone(order_batch_error(result, "BUY"))

    @patch("rebalance_roth.time.sleep")
    @patch("rebalance_roth.time.monotonic", side_effect=[0, 0, 11])
    def test_wait_reports_timed_out_buy_as_open(self, _, __):
        broker = self.make_broker([{"state": "queued"}])

        result = broker.wait_for_orders(["buy-a"], timeout_seconds=10)
        error = order_batch_error(result, "BUY")

        self.assertEqual(result.pending, frozenset({"buy-a"}))
        self.assertIsNotNone(error)
        self.assertIn("still open", str(error))

    @patch("rebalance_roth.time.monotonic", side_effect=[0, 0])
    def test_wait_reports_rejected_buy(self, _):
        broker = self.make_broker([{"state": "rejected"}])

        result = broker.wait_for_orders(["buy-a"], timeout_seconds=10)
        error = order_batch_error(result, "BUY")

        self.assertEqual(result.failed, {"buy-a": "rejected"})
        self.assertIsNotNone(error)
        self.assertIn("did not fill", str(error))

    @patch("rebalance_roth.time.monotonic", side_effect=[0, 0])
    def test_wait_reports_canceled_buy(self, _):
        broker = self.make_broker([{"state": "canceled"}])

        result = broker.wait_for_orders(["buy-a"], timeout_seconds=10)
        error = order_batch_error(result, "BUY")

        self.assertEqual(result.failed, {"buy-a": "canceled"})
        self.assertIsNotNone(error)
        self.assertIn("did not fill", str(error))

    def test_batch_error_reports_both_failed_and_open_orders(self):
        result = OrderBatchResult(
            states={"buy-a": "rejected", "buy-b": "queued"},
            pending=frozenset({"buy-b"}),
        )

        error = order_batch_error(result, "BUY")

        self.assertIsNotNone(error)
        self.assertIn("buy-a: rejected", str(error))
        self.assertIn("buy-b", str(error))
        self.assertIn("still open", str(error))

    @patch("builtins.input", return_value="EXECUTE R123")
    def test_execute_waits_for_buy_fill_and_rechecks_underweights(self, _):
        before = Snapshot(equity=Decimal(100), buying_power=Decimal(110), positions={})
        after = Snapshot(
            equity=Decimal(100),
            buying_power=Decimal(10),
            positions={"AAA": Position("AAA", Decimal(1), Decimal(100))},
        )
        wait_for_orders = Mock(
            return_value=OrderBatchResult(
                states={"buy-a": "filled"}, pending=frozenset()
            )
        )
        broker = cast(
            RobinhoodBroker,
            SimpleNamespace(
                account_number="R123",
                snapshot=Mock(side_effect=[before, before, after]),
                ensure_regular_market_open=Mock(),
                submit_buy=Mock(return_value="buy-a"),
                wait_for_orders=wait_for_orders,
            ),
        )
        output = io.StringIO()

        with redirect_stdout(output):
            execute_rebalance(
                broker,
                {"AAA": Decimal(100)},
                minimum_trade=Decimal(1),
                drift_percent=Decimal(0),
                sell_timeout=10,
                excluded=set(),
                buy_timeout=20,
            )

        self.assertIn("Accepted BUY AAA", output.getvalue())
        self.assertIn("Waiting for 1 accepted buy", output.getvalue())
        self.assertIn("No remaining underweights", output.getvalue())
        self.assertIn("Verified 1 buy order(s) filled", output.getvalue())
        wait_for_orders.assert_called_once_with(["buy-a"], 20)

    @patch("builtins.input", return_value="EXECUTE R123")
    def test_partial_buy_submission_monitors_accepted_order_and_reports_gap(self, _):
        before = Snapshot(equity=Decimal(100), buying_power=Decimal(110), positions={})
        after = Snapshot(
            equity=Decimal(100),
            buying_power=Decimal(60),
            positions={"AAA": Position("AAA", Decimal(1), Decimal(50))},
        )
        wait_for_orders = Mock(
            return_value=OrderBatchResult(
                states={"buy-a": "filled"}, pending=frozenset()
            )
        )
        broker = cast(
            RobinhoodBroker,
            SimpleNamespace(
                account_number="R123",
                snapshot=Mock(side_effect=[before, before, after]),
                ensure_regular_market_open=Mock(),
                submit_buy=Mock(side_effect=["buy-a", RuntimeError("rejected")]),
                wait_for_orders=wait_for_orders,
            ),
        )
        output = io.StringIO()

        with (
            redirect_stdout(output),
            self.assertRaisesRegex(RebalanceError, "Buy submission stopped"),
        ):
            execute_rebalance(
                broker,
                {"AAA": Decimal(50), "BBB": Decimal(50)},
                minimum_trade=Decimal(1),
                drift_percent=Decimal(0),
                sell_timeout=10,
                excluded=set(),
                buy_timeout=20,
            )

        self.assertIn("Accepted BUY AAA", output.getvalue())
        self.assertIn("BBB", output.getvalue())
        wait_for_orders.assert_called_once_with(["buy-a"], 20)


class OfflineCliEndToEndTests(unittest.TestCase):
    def test_excluded_holding_is_untouched_in_cli_preview(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            targets = directory / "targets.csv"
            positions = directory / "positions.csv"
            targets.write_text("ticker,target_percent\nSGOV,100\n", encoding="utf-8")
            positions.write_text(
                "ticker,quantity,price\nVOO,2,100\nSGOV,8,100\n",
                encoding="utf-8",
            )

            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("rebalance_roth.py")),
                    str(targets),
                    "--positions",
                    str(positions),
                    "--exclude",
                    "VOO",
                ],
                capture_output=True,
                check=False,
                text=True,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rebalance equity: $800.00", result.stdout)
        self.assertIn("Excluded holdings (untouched): VOO", result.stdout)
        self.assertIn("No trades exceed", result.stdout)
        self.assertNotIn("SELL  VOO", result.stdout)

    def test_offline_execute_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            targets = directory / "targets.csv"
            positions = directory / "positions.csv"
            targets.write_text("ticker,target_percent\nSGOV,100\n", encoding="utf-8")
            positions.write_text(
                "ticker,quantity,price\nSGOV,8,100\n", encoding="utf-8"
            )

            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("rebalance_roth.py")),
                    str(targets),
                    "--positions",
                    str(positions),
                    "--execute",
                ],
                capture_output=True,
                check=False,
                text=True,
            )

        self.assertEqual(result.returncode, 2)
        self.assertIn("offline plan mode and cannot execute", result.stderr)


if __name__ == "__main__":
    unittest.main()
