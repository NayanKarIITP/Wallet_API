"""HTTP/JSON layer over Wallet. Standard library only.

POST /accounts                      {"name": "..."}               -> 201 account
POST /accounts/{id}/deposits        {"amount": 5000}              -> 201 deposit
POST /transfers                     {"from": id, "to": id, "amount": 100} -> 201 transfer
GET  /accounts/{id}                                               -> 200 account (balance in paise)
GET  /                                                            -> 200 service info

Any POST may send an `Idempotency-Key` header; a repeat replays the first result
(with header `Idempotent-Replayed: true`).
"""
import hashlib
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service import Wallet, WalletError

ACCOUNT = re.compile(r"^/accounts/([A-Za-z0-9_]+)$")
DEPOSITS = re.compile(r"^/accounts/([A-Za-z0-9_]+)/deposits$")
MAX_BODY = 64 * 1024


def make_handler(wallet: Wallet):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep test output quiet
            pass

        def _send(self, status, body, replayed=False):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if replayed:
                self.send_header("Idempotent-Replayed", "true")
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise WalletError("request body too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw)
            except ValueError:
                raise WalletError("request body must be JSON")
            if not isinstance(body, dict):
                raise WalletError("request body must be a JSON object")
            return body

        def do_GET(self):
            try:
                if self.path == "/":
                    return self._send(200, {
                        "service": "wallet-api",
                        "amounts": "integer paise",
                        "endpoints": [
                            "POST /accounts",
                            "POST /accounts/{id}/deposits",
                            "POST /transfers",
                            "GET /accounts/{id}",
                        ],
                    })
                m = ACCOUNT.match(self.path)
                if not m:
                    return self._send(404, {"error": "not_found", "message": "no such route"})
                self._send(200, wallet.get_account(m.group(1)))
            except WalletError as e:
                self._send(e.status, e.to_dict())

        def do_POST(self):
            try:
                body = self._body()
                key = self.headers.get("Idempotency-Key")
                # Same key + same method/path/body = same request.
                fp = hashlib.sha256(
                    f"POST {self.path} {json.dumps(body, sort_keys=True)}".encode()
                ).hexdigest()
                idem = {"idempotency_key": key, "fingerprint": fp}

                if self.path == "/accounts":
                    result = wallet.create_account(body.get("name", ""), **idem)
                elif self.path == "/transfers":
                    result = wallet.transfer(body.get("from"), body.get("to"), body.get("amount"), **idem)
                elif m := DEPOSITS.match(self.path):
                    result = wallet.deposit(m.group(1), body.get("amount"), **idem)
                else:
                    return self._send(404, {"error": "not_found", "message": "no such route"})
                status, payload, replayed = result
                self._send(status, payload, replayed)
            except WalletError as e:
                self._send(e.status, e.to_dict())

    return Handler


def make_server(wallet: Wallet, host="127.0.0.1", port=8000):
    return ThreadingHTTPServer((host, port), make_handler(wallet))
