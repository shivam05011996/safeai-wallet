# Wallet API

Start with `uv run uvicorn app.main:app`. Try the four endpoints at [localhost:8000/docs](http://127.0.0.1:8000/docs). Run tests with `uv run pytest`.

| Method and path | Body |
| --- | --- |
| `POST /accounts` | None. Creates a zero-balance account and returns its ID. |
| `POST /accounts/{id}/deposit` | `{"amount_minor": 1000}` |
| `POST /transfers` | `{"source_account_id": "<id>", "target_account_id": "<id>", "amount_minor": 250}` |
| `GET /accounts/{id}` | None. Returns the ID and balance. |

All amounts and balances are integer paise. Insufficient funds and balance overflow return `400`, unknown accounts return `404`, and invalid input returns `422`.

Deposits and transfers accept an optional `Idempotency-Key`. A successful request is replayed for the same operation, key, and payload. Reusing a successful key with a different payload returns `409`. Failed requests leave the key available for retry.

SQLite persists balances and idempotency results in `paise-wallet.sqlite3`. Set `WALLET_DB` to use a different file. `BEGIN IMMEDIATE` serializes writers, and each transfer commits its debit and credit together.
