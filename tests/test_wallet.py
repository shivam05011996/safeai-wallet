import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.fx_graph import FXCache, FXGraph, Rates, fetch_rates
from app.main import create_app
from app.models import MAX_MINOR, Currency as C

RATES: Rates = {
    (C.INR, C.USD): Decimal("0.012"),
    (C.USD, C.GBP): Decimal("0.8"),
    (C.USD, C.JPY): Decimal("150"),
    (C.JPY, C.USD): Decimal("0.0067"),
}


def login(client: TestClient, username: str = "alice") -> httpx.Response:
    return client.post("/auth/login", json={"username": username})


def authenticate(client: TestClient, username: str = "alice") -> httpx.Response:
    result = login(client, username)
    assert result.status_code in {200, 201}
    client.headers["Authorization"] = f"Bearer {result.json()['token']}"
    return result


def create(client: TestClient, currency: str = "INR") -> str:
    result = client.post("/accounts", json={"currency": currency})
    assert result.status_code == 201
    return result.json()["id"]


def deposit(client: TestClient, account_id: str, amount: Any, key: str | None = None) -> httpx.Response:
    return client.post(f"/accounts/{account_id}/deposit", json={"amount_minor": amount},
                       headers={"Idempotency-Key": key} if key else {})


def transfer(
    client: TestClient, source: str, target: str, amount: int, key: str | None = None
) -> httpx.Response:
    return client.post(
        "/transfers",
        json={"source_account_id": source, "target_account_id": target, "amount_minor": amount},
        headers={"Idempotency-Key": key} if key else {},
    )


def balance(client: TestClient, account_id: str) -> int:
    result = client.get(f"/accounts/{account_id}")
    assert result.status_code == 200
    return result.json()["balance_minor"]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "wallet.sqlite3"


@pytest.fixture
def client(db: Path) -> Iterator[TestClient]:
    with TestClient(create_app(db, FXCache(lambda: RATES))) as test_client:
        authenticate(test_client)
        yield test_client


@pytest.mark.parametrize(("source_currency", "target_currency", "amount", "credit", "path", "rate"), [
    ("INR", "INR", 100, 100, ["INR"], "1"),
    ("USD", "JPY", 1, 2, ["USD", "JPY"], "150"),
    ("JPY", "USD", 1, 1, ["JPY", "USD"], "0.0067"),
    ("INR", "GBP", 10_000, 96, ["INR", "USD", "GBP"], "0.0096"),
])
def test_transfer_and_ledger(
    client: TestClient, db: Path, source_currency: str, target_currency: str,
    amount: int, credit: int, path: list[str], rate: str,
) -> None:
    source = create(client, source_currency)
    target = create(client, target_currency)
    assert deposit(client, source, amount).status_code == 200
    result = transfer(client, source, target, amount)
    assert result.status_code == 201
    body = result.json()
    assert body["fx_path"] == path
    assert body["effective_rate"] == rate
    assert body["debited_minor"] == amount
    assert body["credited_minor"] == credit
    assert balance(client, source) == 0
    assert balance(client, target) == credit
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT fx_path, effective_rate, debited_minor, credited_minor FROM transfers"
        ).fetchone() == (json.dumps(path), rate, amount, credit)


def test_missing_accounts_and_same_currency_skip_fx(db: Path) -> None:
    def unexpected_fetch() -> Rates:
        pytest.fail("Unexpected FX call")

    with TestClient(create_app(db, FXCache(unexpected_fetch))) as client:
        authenticate(client)
        default_account = client.post("/accounts")
        assert default_account.status_code == 201
        assert default_account.json()["currency"] == "INR"
        source = default_account.json()["id"]
        target = create(client)
        missing = str(uuid4())
        assert transfer(client, missing, target, 1, "transfer").status_code == 404
        assert transfer(client, source, missing, 1, "transfer").status_code == 404
        assert deposit(client, missing, 1, "deposit").status_code == 404
        assert deposit(client, source, 1, "deposit").status_code == 200
        assert transfer(client, source, target, 1, "transfer").status_code == 201


def test_rejections_leave_balances_intact(client: TestClient) -> None:
    source = create(client, "USD")
    target = create(client, "EUR")
    jpy = create(client, "JPY")
    assert deposit(client, source, 1).status_code == 200
    assert deposit(client, jpy, MAX_MINOR).status_code == 200
    for destination, amount, detail in [
        (target, 2, "Insufficient funds"),
        (target, 1, "No FX path between account currencies"),
        (jpy, 1, "Destination balance would overflow"),
    ]:
        result = transfer(client, source, destination, amount)
        assert result.status_code == 400
        assert result.json()["detail"] == detail
    assert balance(client, source) == 1
    assert balance(client, target) == 0
    assert balance(client, jpy) == MAX_MINOR


def test_validation_does_not_reserve_key(client: TestClient) -> None:
    assert client.post("/accounts", json={"currency": "XYZ"}).status_code == 422
    source = create(client)
    for bad in (True, 1.0, "1", 0, MAX_MINOR + 1):
        assert deposit(client, source, bad, "valid-later").status_code == 422
    assert deposit(client, source, 1, "valid-later").status_code == 200
    assert transfer(client, source, source, 1).status_code == 422


def test_replay_survives_restart(client: TestClient, db: Path) -> None:
    source, target = create(client), create(client)
    declined = transfer(client, source, target, 50, "declined")
    funded = deposit(client, source, 100, "deposit")
    sent = transfer(client, source, target, 50, "sent")
    assert (declined.status_code, funded.status_code, sent.status_code) == (400, 200, 201)
    with TestClient(create_app(db, FXCache(lambda: RATES))) as reopened:
        assert authenticate(reopened).status_code == 200
        for result, original in [
            (deposit(reopened, source, 100, "deposit"), funded),
            (transfer(reopened, source, target, 50, "sent"), sent),
            (transfer(reopened, source, target, 50, "declined"), declined),
        ]:
            assert (result.status_code, result.content) == (original.status_code, original.content)
        assert deposit(reopened, target, 100, "deposit").status_code == 409
        assert transfer(reopened, source, target, 49, "sent").status_code == 409
        assert balance(reopened, source) == balance(reopened, target) == 50


@pytest.mark.parametrize("shared_key", [False, True])
def test_concurrent_transfers(client: TestClient, db: Path, shared_key: bool) -> None:
    source, target = create(client), create(client)
    assert deposit(client, source, 100).status_code == 200

    def send(_: int) -> httpx.Response:
        return transfer(client, source, target, 10, "same-key" if shared_key else None)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(send, range(32)))
    if shared_key:
        assert {(result.status_code, result.content) for result in results} == {
            (201, results[0].content)
        }
    else:
        assert sorted(result.status_code for result in results) == [201] * 10 + [400] * 22
    count = 1 if shared_key else 10
    assert balance(client, source) == 100 - 10 * count
    assert balance(client, target) == 10 * count
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("SELECT count(*) FROM transfers").fetchone() == (count,)


def test_busy_does_not_reserve_key(db: Path) -> None:
    with TestClient(create_app(db, busy_timeout=0.02)) as client:
        authenticate(client)
        source, target = create(client), create(client)
        assert deposit(client, source, 2).status_code == 200
        with sqlite3.connect(db, isolation_level=None) as lock:
            lock.execute("BEGIN IMMEDIATE")
            assert transfer(client, source, target, 1, "retry").status_code == 503
            lock.execute("ROLLBACK")
        assert transfer(client, source, target, 2, "retry").status_code == 201


def test_shortest_path_zero_credit_and_exact_product() -> None:
    graph = FXGraph({**RATES, (C.INR, C.GBP): Decimal("0.0001")})
    direct = graph.convert(C.INR, C.GBP, 1)
    assert direct is not None
    assert direct.path == [C.INR, C.GBP]
    assert direct.credited_minor == 0
    rate = Decimal("0.499999999999999999999999999999999999")
    precise = FXGraph({(C.USD, C.EUR): rate, (C.EUR, C.GBP): Decimal("1")})
    converted = precise.convert(C.USD, C.GBP, 1)
    assert converted is not None
    assert converted.rate == rate
    assert converted.credited_minor == 0


def test_cache_refresh_and_fallback() -> None:
    now = 0.0
    calls = 0

    def fetch() -> Rates:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise httpx.ConnectError("offline")
        return RATES

    cache = FXCache(fetch, ttl=60, clock=lambda: now)
    initial = cache.snapshot()
    assert cache.snapshot() is initial
    now = 60
    fallback = cache.snapshot()
    assert fallback is not initial
    assert fallback.convert(C.EUR, C.JPY, 100) is not None
    assert cache.snapshot() is fallback
    now = 120
    assert cache.snapshot() is not fallback
    assert calls == 3


def test_provider_preserves_decimal_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def get(url: str, **kwargs: Any) -> httpx.Response:
        assert url.endswith("/v2/rates")
        params = kwargs["params"]
        assert params["base"] not in params["quotes"].split(",")
        if params["base"] != C.USD:
            return httpx.Response(200, request=httpx.Request("GET", url), json=[])
        assert "JPY" in params["quotes"]
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            content=b'[{"base":"USD","quote":"JPY","rate":150.1234567890123456789}]',
        )

    monkeypatch.setattr(httpx, "get", get)
    assert fetch_rates() == {(C.USD, C.JPY): Decimal("150.1234567890123456789")}


def test_login_reuses_token_after_restart_and_rejects_blank_username(db: Path) -> None:
    with TestClient(create_app(db)) as first_client:
        assert login(first_client, "   ").status_code == 422
        first = login(first_client, "alice")
        assert first.status_code == 201
        assert first.headers["Cache-Control"] == "no-store"
        assert first.json()["username"] == "alice"
    with TestClient(create_app(db)) as second_client:
        relogin = authenticate(second_client)
        assert relogin.status_code == 200
        assert relogin.json() == first.json()
        assert second_client.post("/accounts").status_code == 201


@pytest.mark.parametrize("authorization", [None, "Bearer bad-token", "Basic abc"])
def test_protected_routes_require_bearer_token(db: Path, authorization: str | None) -> None:
    account_id, other = str(uuid4()), str(uuid4())
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(create_app(db)) as client:
        for method, path, payload in [
            ("POST", "/accounts", {}),
            ("GET", f"/accounts/{account_id}", None),
            ("POST", f"/accounts/{account_id}/deposit", {"amount_minor": 1}),
            ("POST", "/transfers", {
                "source_account_id": account_id, "target_account_id": other, "amount_minor": 1,
            }),
        ]:
            result = client.request(method, path, json=payload, headers=headers)
            assert result.status_code == 401
            assert result.headers["WWW-Authenticate"] == "Bearer"


def test_ownership_before_fx_and_cross_user_transfer(db: Path) -> None:
    calls = 0

    def get_rates() -> Rates:
        nonlocal calls
        calls += 1
        return RATES

    app = create_app(db, FXCache(get_rates))
    with TestClient(app) as alice, TestClient(app) as bob:
        authenticate(alice)
        authenticate(bob, "bob")
        source, target = create(alice, "USD"), create(bob, "JPY")
        assert alice.get(f"/accounts/{target}").status_code == 403
        assert bob.get(f"/accounts/{source}").status_code == 403
        assert bob.get(f"/accounts/{uuid4()}").status_code == 404
        assert deposit(bob, source, 100, "deposit").status_code == 403
        assert transfer(bob, source, target, 100, "send").status_code == 403
        assert calls == 0

        assert deposit(alice, source, 100, "deposit").status_code == 200
        assert deposit(bob, target, 1, "deposit").status_code == 200
        assert deposit(bob, target, 2, "deposit").status_code == 409

        sent = transfer(alice, source, target, 100, "send")
        assert sent.status_code == 201
        assert sent.json()["credited_minor"] == 150
        assert transfer(alice, source, target, 100, "send").content == sent.content
        assert transfer(bob, target, source, 100, "send").status_code == 201
        assert calls == 1
        assert balance(alice, source) == 67
        assert balance(bob, target) == 51


def test_legacy_database_keeps_balances_but_does_not_assign_ownership(db: Path) -> None:
    legacy_id = str(uuid4())
    with sqlite3.connect(db) as connection:
        connection.execute(
            """CREATE TABLE accounts (
                id TEXT PRIMARY KEY, currency TEXT NOT NULL,
                balance_minor INTEGER NOT NULL DEFAULT 0
                    CHECK (typeof(balance_minor) = 'integer' AND balance_minor >= 0)
            )"""
        )
        connection.execute("INSERT INTO accounts VALUES (?, 'INR', 500)", (legacy_id,))

    with TestClient(create_app(db)) as client:
        authenticate(client)
        assert client.get(f"/accounts/{legacy_id}").status_code == 403
        assert deposit(client, legacy_id, 1).status_code == 403
        wallet = create(client)
        assert deposit(client, wallet, 10).status_code == 200
        assert transfer(client, legacy_id, wallet, 1).status_code == 403
        assert transfer(client, wallet, legacy_id, 1).status_code == 403
        assert balance(client, wallet) == 10

    with sqlite3.connect(db) as connection:
        assert connection.execute(
            "SELECT owner_id, balance_minor FROM accounts WHERE id=?", (legacy_id,)
        ).fetchone() == (None, 500)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
