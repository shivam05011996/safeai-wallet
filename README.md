# Multi-Currency Wallet

Python 3.11+ · FastAPI · Pydantic v2 · SQLite

## Run locally

From this directory, start the server with one command. With [uv](https://docs.astral.sh/uv/) installed, it resolves dependencies and creates the environment automatically. The service creates `wallet.sqlite3` on startup. Set `WALLET_DB` to use another path.

```sh
uv run uvicorn app.main:app
```

Open [the API docs](http://127.0.0.1:8000/docs). In an activated project environment, run the offline suite with plain `pytest`. From a fresh checkout, `uv run pytest` sets up the environment and runs the same suite. No running server is required.

## Login and re-login

Username-only login is for local demos. Anyone who knows a username can retrieve its bearer token. Keep the server on loopback and use test funds. A real deployment needs verified credentials or an identity provider before issuing tokens.

```sh
# First login returns 201 with user_id, username, and token.
curl -sS http://127.0.0.1:8000/auth/login \
  -H 'Content-Type: application/json' -d '{"username":"alice"}'

# Repeat the same request later to get 200 with the same token and user ID.
# Paste the returned token into the shell variable.
TOKEN='<token>'
curl -sS http://127.0.0.1:8000/accounts \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"currency":"USD"}'
```

Use the same bearer token on balance reads, deposits, and transfers. Wallets created before ownership was introduced retain their balances and ledger history. They remain inaccessible to API callers and cannot receive transfers until an operator assigns a verified owner. Old anonymous idempotency records remain in SQLite and are outside authenticated users' key scopes.

## API

| Method and path | Input | Success |
| --- | --- | --- |
| `POST /auth/login` | Non-empty `username` | `201` for a new user or `200` on re-login, with `user_id`, `username`, and `token` |
| `POST /accounts` | Optional body with `currency`. Defaults to `INR`. | `201` with `id`, `currency`, `balance_minor` |
| `GET /accounts/{id}` | Account UUID | `200` with the account balance and currency |
| `POST /accounts/{id}/deposit` | `amount_minor` | `200` with the updated account |
| `POST /transfers` | `source_account_id`, `target_account_id`, `amount_minor` | `201` with transfer ID, account IDs, currencies, `debited_minor`, `credited_minor`, `fx_path`, and `effective_rate` |

All wallet routes require a bearer token. Missing or invalid credentials return `401`. Account creation assigns ownership to the caller. Balance reads and simulated deposits are owner-only. Transfers require ownership of the debit wallet and can credit any assigned wallet. Unauthorized wallet access returns `403`.

Deposits and transfers accept `Idempotency-Key`. Keys are scoped to the authenticated user and operation, and a deposit fingerprint includes the account UUID. A retry replays the original status and JSON body for a successful write or terminal business rejection. A different payload with the same key returns `409`. Unknown accounts return `404` and leave the key available. Validation failures (`422`) and SQLite busy timeouts (`503`) also leave the key available. Insufficient funds, an unreachable FX route, a zero-rounded credit, and balance overflow return `400`.

## Manual smoke test

Start the server in one terminal with a fresh database so the exercises use test wallets and funds.

```sh
WALLET_DB="$(mktemp -d)/wallet.sqlite3" uv run uvicorn app.main:app
```

In another terminal, run the block below with Bash, `curl`, and `jq`. Each request checks its HTTP status. Failed checks print the step or response and stop the walkthrough.

```bash
(
set -eu
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
BODY="$(mktemp)"
trap 'rm -f "$BODY"' EXIT

request() {
  local expected="$1" method="$2" path="$3" actual
  shift 3
  actual="$(curl -sS -o "$BODY" -w '%{http_code}' -X "$method" "$BASE_URL$path" "$@")"
  if [[ "$actual" != "$expected" ]]; then
    printf '%s %s expected %s, got %s\n' "$method" "$path" "$expected" "$actual" >&2
    cat "$BODY" >&2
    exit 1
  fi
  printf '%s %s → %s\n' "$method" "$path" "$actual" >&2
}

json=(-H 'Content-Type: application/json')
request 201 POST /auth/login "${json[@]}" -d '{"username":"alice"}'
alice="$(jq -er .token "$BODY")"
request 200 POST /auth/login "${json[@]}" -d '{"username":"alice"}'
jq -e --arg token "$alice" '.token == $token' "$BODY" >/dev/null
request 201 POST /auth/login "${json[@]}" -d '{"username":"bob"}'
bob="$(jq -er .token "$BODY")"
a=(-H "Authorization: Bearer $alice")
b=(-H "Authorization: Bearer $bob")

# Create Alice's two INR wallets and Bob's JPY wallet.
request 401 POST /accounts
request 201 POST /accounts "${a[@]}"
source="$(jq -er '. | select(.currency == "INR" and .balance_minor == 0) | .id' "$BODY")"
request 201 POST /accounts "${a[@]}" "${json[@]}" -d '{"currency":"INR"}'
inr="$(jq -er .id "$BODY")"
request 201 POST /accounts "${b[@]}" "${json[@]}" -d '{"currency":"JPY"}'
jpy="$(jq -er .id "$BODY")"

# Fund Alice's source wallet with 10,000 paise. A deposit replay cannot add funds twice.
fund=(-H 'Idempotency-Key: demo-deposit' -d '{"amount_minor":10000}')
request 200 POST "/accounts/$source/deposit" "${a[@]}" "${json[@]}" "${fund[@]}"
request 200 POST "/accounts/$source/deposit" "${a[@]}" "${json[@]}" "${fund[@]}"
jq -e '.balance_minor == 10000' "$BODY" >/dev/null
request 422 POST "/accounts/$source/deposit" "${a[@]}" "${json[@]}" -d '{"amount_minor":1.5}'
request 403 GET "/accounts/$source" "${b[@]}"
request 403 POST "/accounts/$source/deposit" "${b[@]}" "${json[@]}" -d '{"amount_minor":1}'

transfer_body() {
  jq -nc --arg from "$source" --arg to "$1" --argjson amount "$2" \
    '{source_account_id:$from, target_account_id:$to, amount_minor:$amount}'
}

# Send 500 paise to Alice's second wallet, then send 2,000 paise to Bob in JPY.
request 201 POST /transfers "${a[@]}" "${json[@]}" -d "$(transfer_body "$inr" 500)"
jq -e '.fx_path == ["INR"] and .effective_rate == "1" and .credited_minor == 500' "$BODY" >/dev/null
fx_payload="$(transfer_body "$jpy" 2000)"
request 403 POST /transfers "${b[@]}" "${json[@]}" -d "$fx_payload"
fx_key=(-H 'Idempotency-Key: demo-fx-transfer')
request 201 POST /transfers "${a[@]}" "${json[@]}" "${fx_key[@]}" -d "$fx_payload"
original="$(cat "$BODY")"
credited="$(jq -er '
  select(.debited_minor == 2000 and .source_currency == "INR" and .target_currency == "JPY"
    and .fx_path[0] == "INR" and .fx_path[-1] == "JPY" and (.effective_rate | tonumber) > 0)
  | .credited_minor | select(. > 0 and . == floor)
' "$BODY")"
jq '{fx_path, effective_rate, debited_minor, credited_minor}' "$BODY"

# The original response is replayed byte for byte. Changed amounts conflict.
request 201 POST /transfers "${a[@]}" "${json[@]}" "${fx_key[@]}" -d "$fx_payload"
[[ "$(cat "$BODY")" == "$original" ]]
request 409 POST /transfers "${a[@]}" "${json[@]}" "${fx_key[@]}" -d "$(transfer_body "$jpy" 2001)"
request 400 POST /transfers "${a[@]}" "${json[@]}" -d "$(transfer_body "$inr" 7501)"
jq -e '.detail == "Insufficient funds"' "$BODY" >/dev/null
request 404 GET /accounts/00000000-0000-0000-0000-000000000000 "${a[@]}"

# Check all three balances after the replays and rejected operations.
request 200 GET "/accounts/$source" "${a[@]}"
jq -e '.currency == "INR" and .balance_minor == 7500' "$BODY" >/dev/null
request 200 GET "/accounts/$inr" "${a[@]}"
jq -e '.currency == "INR" and .balance_minor == 500' "$BODY" >/dev/null
request 200 GET "/accounts/$jpy" "${b[@]}"
jq -e --argjson credit "$credited" '.currency == "JPY" and .balance_minor == $credit' "$BODY" >/dev/null
printf 'Smoke test passed. Bob received %s yen.\n' "$credited"
)
```

The live FX credit varies with the rate snapshot. To exercise a guaranteed multi-hop route, stop the first server and start this offline variant with another fresh database. Rerun the same block. The FX result should show `["INR","USD","JPY"]`, rate `"1.800"`, and a 36-yen credit.

```sh
WALLET_DB="$(mktemp -d)/wallet.sqlite3" uv run python -c 'import os; from pathlib import Path; import uvicorn; from app.fx_graph import FALLBACK_RATES, FXCache; from app.main import create_app; uvicorn.run(create_app(Path(os.environ["WALLET_DB"]), FXCache(lambda: FALLBACK_RATES)))'
```

## Architecture

- **Money.** Amounts and balances are signed 64-bit SQLite integers. INR, USD, EUR, and GBP have two minor-unit digits. JPY has zero. FX multiplies finite decimal rates exactly and applies one `ROUND_HALF_UP` rounding in destination minor units.
- **Routing.** BFS picks the fewest directed hops, with alphabetical tie-breaking. Cross-currency transfers look up both accounts before refreshing FX and use a single immutable-in-use graph snapshot. Same-currency transfers bypass FX.
- **Rates.** The service fetches the latest available reference rates from Frankfurter, caches a graph for 60 seconds per process, and uses a fixed USD-centered table when a refresh fails. Frankfurter's reference rates update on the providers' publication schedules. The fixed fallback is for local and demo use. [Frankfurter API documentation](https://frankfurter.dev/)
- **Writes.** Per-request SQLite connections use WAL, `synchronous=NORMAL`, and explicit `BEGIN IMMEDIATE`. Guarded balance updates, the ledger entry, and the idempotency result commit atomically. The transaction rechecks balances and the idempotency key after acquiring the write lock.

## One thing I'd change

Issue expiring FX quotes with a quote ID, directed path, rate, and credited amount. Require acceptance of that quote at execution so the customer can approve the exact credit before debiting their account.
