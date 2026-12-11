"""Wallet core: accounts, deposits, transfers. Money is always integer paise.

Every write runs in its own SQLite transaction opened with BEGIN IMMEDIATE, which
takes the database write lock up front. That serialises writers, so a balance
check and the debit that depends on it can never interleave with another
transfer. The debit is also a conditional UPDATE (`balance >= amount`), and the
schema has CHECK (balance >= 0) as a last line of defence.
"""
import json
import sqlite3
import uuid

MAX_AMOUNT = 10**15  # 10 trillion rupees; keeps sums far from int64 overflow

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    balance    INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Append-only ledger: every movement of money is recorded.
CREATE TABLE IF NOT EXISTS entries (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_account TEXT REFERENCES accounts(id),
    to_account   TEXT NOT NULL REFERENCES accounts(id),
    amount       INTEGER NOT NULL CHECK (amount > 0),
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key          TEXT PRIMARY KEY,
    fingerprint  TEXT NOT NULL,
    status       INTEGER NOT NULL,
    response     TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class WalletError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message):
        super().__init__(message)
        self.message = message

    def to_dict(self):
        return {"error": self.code, "message": self.message}


class NotFound(WalletError):
    status = 404
    code = "not_found"


class InsufficientFunds(WalletError):
    status = 409
    code = "insufficient_funds"


class IdempotencyConflict(WalletError):
    status = 422
    code = "idempotency_key_reused"


def validate_amount(amount):
    # bool is a subclass of int in Python; reject it explicitly.
    if type(amount) is not int:
        raise WalletError("amount must be an integer number of paise")
    if amount <= 0:
        raise WalletError("amount must be positive")
    if amount > MAX_AMOUNT:
        raise WalletError(f"amount must be at most {MAX_AMOUNT}")
    return amount


class Wallet:
    def __init__(self, db_path):
        self.db_path = db_path
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _connect(self):
        # isolation_level=None: we issue BEGIN/COMMIT ourselves.
        # timeout: how long a writer waits for the lock before giving up.
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    # ---- writes -----------------------------------------------------------

    def _write(self, op, idempotency_key=None, fingerprint=None):
        """Run op(conn) -> (status, body) in one transaction.

        With an idempotency key, the first successful result is stored in the
        same transaction as the money movement, so either both happen or
        neither does. A repeat with the same key and same request replays the
        stored result; a repeat with a different request is rejected.
        Failed requests (validation, insufficient funds) store nothing, so the
        client can fix the cause and retry with the same key.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key is not None:
                row = conn.execute(
                    "SELECT fingerprint, status, response FROM idempotency_keys WHERE key = ?",
                    (idempotency_key,),
                ).fetchone()
                if row is not None:
                    conn.execute("ROLLBACK")
                    if row["fingerprint"] != fingerprint:
                        raise IdempotencyConflict(
                            "this Idempotency-Key was already used for a different request"
                        )
                    return row["status"], json.loads(row["response"]), True
            status, body = op(conn)
            if idempotency_key is not None:
                conn.execute(
                    "INSERT INTO idempotency_keys (key, fingerprint, status, response) VALUES (?, ?, ?, ?)",
                    (idempotency_key, fingerprint, status, json.dumps(body)),
                )
            conn.execute("COMMIT")
            return status, body, False
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def create_account(self, name="", idempotency_key=None, fingerprint=None):
        if not isinstance(name, str) or len(name) > 200:
            raise WalletError("name must be a string of at most 200 characters")

        def op(conn):
            account_id = "acc_" + uuid.uuid4().hex
            conn.execute("INSERT INTO accounts (id, name) VALUES (?, ?)", (account_id, name))
            return 201, self._account(conn, account_id)

        return self._write(op, idempotency_key, fingerprint)

    def deposit(self, account_id, amount, idempotency_key=None, fingerprint=None):
        validate_amount(amount)

        def op(conn):
            cur = conn.execute(
                "UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, account_id)
            )
            if cur.rowcount == 0:
                raise NotFound(f"account {account_id} not found")
            entry_id = "dep_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO entries (id, kind, to_account, amount) VALUES (?, 'deposit', ?, ?)",
                (entry_id, account_id, amount),
            )
            return 201, {
                "id": entry_id,
                "account_id": account_id,
                "amount": amount,
                "balance": self._account(conn, account_id)["balance"],
            }

        return self._write(op, idempotency_key, fingerprint)

    def transfer(self, from_id, to_id, amount, idempotency_key=None, fingerprint=None):
        validate_amount(amount)
        if not isinstance(from_id, str) or not isinstance(to_id, str):
            raise WalletError("from and to must be account ids")
        if from_id == to_id:
            raise WalletError("cannot transfer to the same account")

        def op(conn):
            if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (to_id,)).fetchone() is None:
                raise NotFound(f"account {to_id} not found")
            # The debit only happens if the money is there.
            cur = conn.execute(
                "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
                (amount, from_id, amount),
            )
            if cur.rowcount == 0:
                if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (from_id,)).fetchone() is None:
                    raise NotFound(f"account {from_id} not found")
                raise InsufficientFunds(f"account {from_id} has less than {amount} paise")
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, to_id))
            entry_id = "txf_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO entries (id, kind, from_account, to_account, amount) "
                "VALUES (?, 'transfer', ?, ?, ?)",
                (entry_id, from_id, to_id, amount),
            )
            return 201, {"id": entry_id, "from": from_id, "to": to_id, "amount": amount}

        return self._write(op, idempotency_key, fingerprint)

    # ---- reads ------------------------------------------------------------

    @staticmethod
    def _account(conn, account_id):
        row = conn.execute(
            "SELECT id, name, balance, created_at FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"account {account_id} not found")
        return dict(row)

    def get_account(self, account_id):
        conn = self._connect()
        try:
            return self._account(conn, account_id)
        finally:
            conn.close()

    def total_balance(self):
        """Sum of all balances; used by tests to check money is conserved."""
        conn = self._connect()
        try:
            return conn.execute("SELECT COALESCE(SUM(balance), 0) FROM accounts").fetchone()[0]
        finally:
            conn.close()
