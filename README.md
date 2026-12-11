# Wallet API

A small wallet service. Accounts hold a balance in **paise** (integers only, never floats), and money moves between them. Python 3.10+, standard library only, SQLite storage. No `pip install` needed.

## Run

```bash
python app.py                 # serves http://127.0.0.1:8000, data in ./wallet.db
python -m unittest -v         # 12 tests, ~13 s
```

Optional env vars: `PORT`, `HOST`, `WALLET_DB`.

## Deploy

Live: https://wallet-api-3hql.onrender.com (free tier: the first request after a quiet spell can take ~30–50 s to wake it)

[render.yaml](render.yaml) deploys it on Render's free tier (New → Blueprint → pick this repo). On the free tier the disk is temporary, so the SQLite data resets when the service redeploys or restarts after sleeping. Keeping data needs a paid persistent disk (set `WALLET_DB` to a path on it) or a move to Postgres.

## API

| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/accounts` | `{"name": "asha"}` | `201` account, balance 0 |
| POST | `/accounts/{id}/deposits` | `{"amount": 10000}` | `201` deposit + new balance |
| POST | `/transfers` | `{"from": id, "to": id, "amount": 2500}` | `201` transfer, or `409 insufficient_funds` |
| GET | `/accounts/{id}` | | `200` account with `balance` |

Errors are `{"error": code, "message": ...}`: `400` bad input, `404` unknown account, `409` insufficient funds, `422` idempotency key reused for a different request.

Any POST may send `Idempotency-Key: <string>`. A repeat with the same key and same body returns the original response (header `Idempotent-Replayed: true`) and moves no money.

```bash
curl -X POST localhost:8000/accounts -d '{"name":"asha"}'
curl -X POST localhost:8000/accounts/<id>/deposits -d '{"amount":10000}'
curl -X POST localhost:8000/transfers -H 'Idempotency-Key: t1' -d '{"from":"<a>","to":"<b>","amount":2500}'
curl localhost:8000/accounts/<id>
```

## How it stays correct

- **No negative balances, three layers deep.** The debit is one conditional statement, `UPDATE ... SET balance = balance - :amt WHERE id = :from AND balance >= :amt`. If no row changes, the transfer is refused. Behind that, the schema has `CHECK (balance >= 0)`.
- **No lost updates under concurrency.** Each write runs in `BEGIN IMMEDIATE`, which takes SQLite's write lock up front, so two transfers can never read the same balance and both spend it. Debit, credit, ledger entry and idempotency record commit together or not at all.
- **Idempotency is in the same transaction as the money.** The key is checked and stored inside the write lock, so 20 concurrent retries with one key still apply once (tested). The key is bound to a fingerprint of method + path + body, so reusing a key for a different request is a `422`, not a silent replay. Refused requests (validation errors, insufficient funds) store nothing, so a client can top up and retry with the same key.
- **Ledger.** Every deposit and transfer is also written to an append-only `entries` table.
- **Persistence.** Everything lives in the SQLite file; a restart loses nothing (tested, including idempotency keys).

## Tests ([tests/test_wallet.py](tests/test_wallet.py))

- Core (over real HTTP): a transfer that works; a transfer that's refused and leaves both balances untouched; transferring the exact balance; bad input (`0`, negative, `1.5`, `"100"`, `true`, same account, unknown accounts).
- Idempotency: same key twice moves money once; same key + different body → 422; 20 concurrent retries with one key → one deposit; a refused request doesn't burn its key.
- Concurrency: 50 threads race to take 10 from an account holding 100, and exactly 10 succeed with the balance at 0. 400 random concurrent transfers across 5 accounts keep the total exactly the same, with no balance negative.
- Restart: reopen the same DB file and balances and idempotency keys are intact.

**Checking the tests themselves:** I ran the concurrency tests against a deliberately broken copy: read the balance, check it in Python, then write, under a plain `BEGIN` and without the `CHECK` constraint. Both tests failed. That shows they catch the race this design guards against.

## Note: how this maps to frty2

The idea I'd carry over from this wallet is that a retried request must not do the work twice. That matters even more on the networks frty2's products run on:

- **Assure**: a dropped video call picks up again at the same step, and Assure works on uploads as slow as 0.3 Mbps. On a link that bad, a phone will often resend a step's result because it never saw the reply. If each step result carried an idempotency key (say `call_id:step_id`), a resent result would return the first answer instead of recording a second pass or fail. A fingerprint check like the wallet's would catch a conflicting resend, such as a different photo for the same step, and send it to the human review queue.
- **Signed webhooks**: the endpoints that receive them can't count on each event arriving exactly once. An event id treated as an idempotency key, stored in the same transaction as the side effect, makes repeated deliveries harmless, exactly as the wallet does for transfers.
- **WAWM**: outgoing messages have a sending cap, and a sent message can't be taken back. An idempotency key on each send means a retrying AI assistant can't message a contact twice, and checking the cap inside the same transaction stops parallel sends from going over it. The wallet test with 50 threads racing to spend one balance is the same problem.

## What I'd change next

- **Make the ledger the source of truth.** Today `accounts.balance` is the source of truth and `entries` is an audit trail written alongside it. In a real system I'd use double-entry postings (every transfer = one debit row + one credit row summing to zero). I'd also add a reconciliation job that asserts `balance == SUM(postings)` per account.
- **Expire idempotency keys** after ~24h and scope them per client/API key, not globally.
- **Move to Postgres** once there's more than one server process. SQLite's single writer serialises *all* transfers, which is simple and correct but caps throughput. In Postgres I'd lock just the two account rows (`SELECT ... FOR UPDATE` in a consistent id order to avoid deadlocks).
- Auth, pagination of a `GET /accounts/{id}/entries` history, and structured request logging.
