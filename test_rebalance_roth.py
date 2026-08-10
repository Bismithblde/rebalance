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
    Position,
    RebalanceError,
    RobinhoodBroker,
    Snapshot,
    apply_exclusions,
    build_parser,
    create_plan,
    execute_rebalance,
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
    def test_accepted_sell_id_is_printed_before_later_submission_fails(self, _):
        snapshot = Snapshot(
            equity=Decimal(100),
            buying_power=Decimal(0),
            positions={
                "AAA": Position("AAA", Decimal(1), Decimal(50)),
                "BBB": Position("BBB", Decimal(1), Decimal(50)),
            },
        )
        broker = cast(
            RobinhoodBroker,
            SimpleNamespace(
                account_number="R123",
                snapshot=Mock(return_value=snapshot),
                ensure_regular_market_open=Mock(),
                submit_sell=Mock(side_effect=["order-a", RuntimeError("rejected")]),
            ),
        )
        output = io.StringIO()

        with redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "rejected"):
            execute_rebalance(
                broker,
                {"CCC": Decimal(100)},
                minimum_trade=Decimal(1),
                drift_percent=Decimal(0),
                sell_timeout=10,
                excluded=set(),
            )

        self.assertIn("Submitted SELL AAA: order order-a", output.getvalue())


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
