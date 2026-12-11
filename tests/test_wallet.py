import json
import os
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from wallet.api import make_server
from wallet.service import InsufficientFunds, Wallet, WalletError


class ApiTestCase(unittest.TestCase):
    """Starts a real server on a free port with a fresh database file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "wallet.db")
        self.wallet = Wallet(self.db)
        self.server = make_server(self.wallet, port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read()), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), e.headers

    def new_account(self, deposit=0):
        status, acc, _ = self.call("POST", "/accounts", {"name": "test"})
        self.assertEqual(status, 201)
        if deposit:
            status, _, _ = self.call("POST", f"/accounts/{acc['id']}/deposits", {"amount": deposit})
            self.assertEqual(status, 201)
        return acc["id"]

    def balance(self, account_id):
        return self.call("GET", f"/accounts/{account_id}")[1]["balance"]


class CoreTests(ApiTestCase):
    def test_transfer_that_works(self):
        a, b = self.new_account(deposit=10_000), self.new_account()
        status, body, _ = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 2_500})
        self.assertEqual(status, 201, body)
        self.assertEqual(self.balance(a), 7_500)
        self.assertEqual(self.balance(b), 2_500)

    def test_transfer_refused_when_it_would_go_below_zero(self):
        a, b = self.new_account(deposit=1_000), self.new_account()
        status, body, _ = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 1_001})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "insufficient_funds")
        # Nothing moved.
        self.assertEqual(self.balance(a), 1_000)
        self.assertEqual(self.balance(b), 0)

    def test_transfer_of_exact_balance_is_allowed(self):
        a, b = self.new_account(deposit=1_000), self.new_account()
        status, _, _ = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 1_000})
        self.assertEqual(status, 201)
        self.assertEqual(self.balance(a), 0)

    def test_root_describes_the_service(self):
        status, body, _ = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body["service"], "wallet-api")

    def test_bad_input_is_rejected(self):
        a, b = self.new_account(deposit=1_000), self.new_account()
        for amount in (0, -5, 1.5, "100", True, None):
            status, _, _ = self.call("POST", "/transfers", {"from": a, "to": b, "amount": amount})
            self.assertEqual(status, 400, amount)
        self.assertEqual(self.call("POST", "/transfers", {"from": a, "to": a, "amount": 1})[0], 400)
        self.assertEqual(self.call("POST", "/transfers", {"from": a, "to": "acc_nope", "amount": 1})[0], 404)
        self.assertEqual(self.call("POST", "/transfers", {"from": "acc_nope", "to": b, "amount": 1})[0], 404)
        self.assertEqual(self.call("GET", "/accounts/acc_nope")[0], 404)
        self.assertEqual(self.balance(a), 1_000)


class IdempotencyTests(ApiTestCase):
    def test_same_key_twice_moves_money_once(self):
        a, b = self.new_account(deposit=10_000), self.new_account()
        req = {"from": a, "to": b, "amount": 3_000}
        hdr = {"Idempotency-Key": "retry-123"}
        s1, first, h1 = self.call("POST", "/transfers", req, hdr)
        s2, second, h2 = self.call("POST", "/transfers", req, hdr)
        self.assertEqual((s1, s2), (201, 201))
        self.assertEqual(first, second)  # same transfer id
        self.assertIsNone(h1.get("Idempotent-Replayed"))
        self.assertEqual(h2.get("Idempotent-Replayed"), "true")
        self.assertEqual(self.balance(a), 7_000)
        self.assertEqual(self.balance(b), 3_000)

    def test_same_key_different_request_is_rejected(self):
        a, b = self.new_account(deposit=10_000), self.new_account()
        hdr = {"Idempotency-Key": "k1"}
        self.call("POST", "/transfers", {"from": a, "to": b, "amount": 100}, hdr)
        status, body, _ = self.call("POST", "/transfers", {"from": a, "to": b, "amount": 999}, hdr)
        self.assertEqual(status, 422)
        self.assertEqual(self.balance(a), 9_900)

    def test_concurrent_retries_with_one_key_apply_once(self):
        a = self.new_account()
        with ThreadPoolExecutor(10) as pool:
            results = list(pool.map(
                lambda _: self.call("POST", f"/accounts/{a}/deposits", {"amount": 500},
                                    {"Idempotency-Key": "dep-1"}),
                range(20),
            ))
        self.assertTrue(all(r[0] == 201 for r in results))
        self.assertEqual(len({r[1]["id"] for r in results}), 1)
        self.assertEqual(self.balance(a), 500)

    def test_refused_request_does_not_burn_the_key(self):
        a, b = self.new_account(deposit=100), self.new_account()
        req, hdr = {"from": a, "to": b, "amount": 500}, {"Idempotency-Key": "k2"}
        self.assertEqual(self.call("POST", "/transfers", req, hdr)[0], 409)
        self.call("POST", f"/accounts/{a}/deposits", {"amount": 400})
        self.assertEqual(self.call("POST", "/transfers", req, hdr)[0], 201)
        self.assertEqual(self.balance(a), 0)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wallet = Wallet(os.path.join(self.tmp.name, "wallet.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_racing_transfers_cannot_overdraw(self):
        """50 threads each try to take 10 paise from an account holding 100."""
        w = self.wallet
        src = w.create_account("src")[1]["id"]
        dst = w.create_account("dst")[1]["id"]
        w.deposit(src, 100)

        def attempt(_):
            try:
                w.transfer(src, dst, 10)
                return True
            except InsufficientFunds:
                return False

        with ThreadPoolExecutor(50) as pool:
            outcomes = list(pool.map(attempt, range(50)))
        self.assertEqual(sum(outcomes), 10)
        self.assertEqual(w.get_account(src)["balance"], 0)
        self.assertEqual(w.get_account(dst)["balance"], 100)

    def test_random_concurrent_transfers_conserve_money(self):
        w = self.wallet
        ids = [w.create_account(f"a{i}")[1]["id"] for i in range(5)]
        for i in ids:
            w.deposit(i, 1_000)
        start_total = w.total_balance()
        rng = random.Random(42)
        jobs = [tuple(rng.sample(ids, 2)) + (rng.randint(1, 400),) for _ in range(400)]

        def attempt(job):
            try:
                w.transfer(*job)
            except InsufficientFunds:
                pass

        with ThreadPoolExecutor(16) as pool:
            list(pool.map(attempt, jobs))
        self.assertEqual(w.total_balance(), start_total)  # nothing appeared or vanished
        self.assertTrue(all(w.get_account(i)["balance"] >= 0 for i in ids))


class PersistenceTests(unittest.TestCase):
    def test_balances_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "wallet.db")
            w1 = Wallet(db)
            a = w1.create_account("a")[1]["id"]
            b = w1.create_account("b")[1]["id"]
            w1.deposit(a, 5_000)
            w1.transfer(a, b, 1_234, idempotency_key="persist-1", fingerprint="f")
            del w1

            w2 = Wallet(db)  # a "restarted" process opening the same file
            self.assertEqual(w2.get_account(a)["balance"], 3_766)
            self.assertEqual(w2.get_account(b)["balance"], 1_234)
            # Idempotency keys survive too: the replay does not move money again.
            _, _, replayed = w2.transfer(a, b, 1_234, idempotency_key="persist-1", fingerprint="f")
            self.assertTrue(replayed)
            self.assertEqual(w2.get_account(a)["balance"], 3_766)


if __name__ == "__main__":
    unittest.main()
