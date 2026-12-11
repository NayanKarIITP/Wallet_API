"""Run the wallet API:  python app.py   (env: PORT, WALLET_DB)"""
import os

from wallet.api import make_server
from wallet.service import Wallet

if __name__ == "__main__":
    db = os.environ.get("WALLET_DB", "wallet.db")
    port = int(os.environ.get("PORT", "8000"))
    server = make_server(Wallet(db), host=os.environ.get("HOST", "127.0.0.1"), port=port)
    print(f"Wallet API on http://{server.server_address[0]}:{port}  (db: {db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
