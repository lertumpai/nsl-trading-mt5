import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

from nsl_iqoption.errors import BrokerError
from nsl_iqoption.journal import OrderJournal
from nsl_iqoption.models import AutoOrigin, Order, OrderState, Product
from nsl_iqoption.protocol import dumps


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "orders.sqlite3"
        self.journal = OrderJournal(self.path)
        self.order = Order(
            "local-1",
            "123",
            "10",
            "practice",
            "USD",
            "76",
            "EURUSD-OTC",
            Product.TURBO,
            "call",
            Decimal("1.01"),
            1,
            2_000_000_040,
            2_000_000_000,
        )

    def tearDown(self):
        self.journal.close()
        self.directory.cleanup()

    def test_round_trip_and_account_filter(self):
        self.journal.save(self.order)
        self.assertEqual(self.journal.get("local-1"), self.order)
        self.assertEqual(self.journal.list("other-user"), [])

    def test_atomic_claim_blocks_duplicate(self):
        self.journal.save(self.order)
        claimed = self.journal.claim("local-1", "request-1", 2_000_000_000)
        self.assertEqual(claimed.state, OrderState.SUBMITTING)
        with self.assertRaises(BrokerError) as caught:
            self.journal.claim("local-1", "request-2", 2_000_000_000)
        self.assertEqual(caught.exception.code, "ORDER_ALREADY_SUBMITTED")

    def test_interrupted_send_recovers_as_unknown(self):
        self.journal.save(self.order)
        self.journal.claim("local-1", "request-1", 2_000_000_000)
        self.journal.close()
        self.journal = OrderJournal(self.path)
        recovered = self.journal.get("local-1")
        self.assertEqual(recovered.state, OrderState.UNKNOWN)
        self.assertEqual(recovered.request_id, "request-1")
        with self.assertRaises(BrokerError):
            self.journal.claim("local-1", "request-2", 2_000_000_000)

    def test_accepted_survives_restart(self):
        self.journal.save(replace(self.order, state=OrderState.ACCEPTED, broker_id="10001"))
        self.journal.close()
        self.journal = OrderJournal(self.path)
        self.assertEqual(self.journal.get("local-1").state, OrderState.ACCEPTED)

    def test_settled_draw_survives_restart_and_cannot_be_sent_again(self):
        settled = replace(
            self.order,
            state=OrderState.SETTLED,
            broker_id="10001",
            gross_return=self.order.amount,
            net_profit=Decimal(0),
        )
        self.journal.save(settled)
        self.journal.close()
        self.journal = OrderJournal(self.path)
        self.assertEqual(self.journal.get("local-1"), settled)
        with self.assertRaises(BrokerError) as caught:
            self.journal.claim("local-1", "another-request", 2_000_000_100)
        self.assertEqual(caught.exception.code, "ORDER_ALREADY_SUBMITTED")

    def test_legacy_manual_payload_survives_auto_migration(self):
        legacy = asdict(self.order)
        for column in ("auto", "acknowledged_at", "settled_at", "entry_price", "payout_percent"):
            del legacy[column]
        with self.journal.db:
            self.journal.db.execute(
                "INSERT INTO orders VALUES (?, ?, ?, NULL, NULL, ?)",
                (self.order.local_id, self.order.user_id, self.order.state, dumps(legacy)),
            )
        self.assertEqual(self.journal.get(self.order.local_id), self.order)
        claimed = self.journal.claim(self.order.local_id, "request-legacy", 2_000_000_000)
        self.assertIsNone(claimed.auto)
        self.assertEqual(claimed.state, OrderState.SUBMITTING)

    def test_auto_reservation_survives_restart_and_deduplicates_across_rounds(self):
        at = 2_000_000_000
        origin = AutoOrigin(
            "round", "plan", 1, "signal", at - 20, at - 1, at, at + 10, "replay", "observe"
        )
        intent = replace(self.order, auto=origin)
        self.journal.save(intent)
        self.journal.close()
        subprocess.run(
            [
                sys.executable,
                "-c",
                """import os, sys
from nsl_iqoption.journal import OrderJournal
journal = OrderJournal(sys.argv[1])
journal.reserve_auto(journal.get('local-1'), 'request-one', 2_000_000_000, lambda orders: None)
os._exit(0)
""",
                str(self.path),
            ],
            check=True,
            timeout=5,
        )
        self.journal = OrderJournal(self.path)
        recovered = self.journal.get(self.order.local_id)
        self.assertEqual(recovered.state, OrderState.UNKNOWN)
        self.assertEqual(recovered.auto, origin)
        second_round = replace(
            intent, local_id="local-2", auto=replace(origin, round_id="new-round")
        )
        with self.assertRaises(BrokerError) as error:
            self.journal.reserve_auto(second_round, "request-two", at + 1, lambda orders: None)
        self.assertEqual(error.exception.code, "AUTO_DUPLICATE")
        self.assertEqual(self.journal.list(), [recovered])
