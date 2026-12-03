from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import MAX_PAISE, create_app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(tmp_path / "wallet.sqlite3")) as test_client:
        yield test_client


def account(client: TestClient) -> str:
    result = client.post("/accounts")
    assert result.status_code == 201
    assert result.json()["balance_minor"] == 0
    return result.json()["id"]


def fund(client: TestClient, account_id: str, amount: int) -> None:
    result = client.post(f"/accounts/{account_id}/deposit", json={"amount_minor": amount})
    assert result.status_code == 200
    assert result.json()["balance_minor"] == amount


def balance(client: TestClient, account_id: str) -> int:
    result = client.get(f"/accounts/{account_id}")
    assert result.status_code == 200
    return result.json()["balance_minor"]


def transfer(source: str, target: str, amount: int) -> dict[str, str | int]:
    return {"source_account_id": source, "target_account_id": target, "amount_minor": amount}


def test_transfer(client: TestClient) -> None:
    source, target = account(client), account(client)
    fund(client, source, 100)
    payload = transfer(source, target, 35)
    result = client.post("/transfers", json=payload)
    assert result.status_code == 201
    assert result.json() == payload
    assert (balance(client, source), balance(client, target)) == (65, 35)


def test_insufficient_funds(client: TestClient) -> None:
    source, target = account(client), account(client)
    fund(client, source, 100)
    result = client.post("/transfers", json=transfer(source, target, 101))
    assert result.status_code == 400
    assert result.json()["detail"] == "Insufficient funds"
    assert (balance(client, source), balance(client, target)) == (100, 0)


def test_destination_overflow_rolls_back_debit(client: TestClient) -> None:
    source, target = account(client), account(client)
    fund(client, source, 1)
    fund(client, target, MAX_PAISE)
    result = client.post("/transfers", json=transfer(source, target, 1))
    assert result.status_code == 400
    assert (balance(client, source), balance(client, target)) == (1, MAX_PAISE)


def test_idempotency_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "wallet.sqlite3"
    headers = {"Idempotency-Key": "same-key"}
    with TestClient(create_app(path)) as client:
        source, target = account(client), account(client)
        deposit_path = f"/accounts/{source}/deposit"
        deposit = {"amount_minor": 100}
        first_deposit = client.post(deposit_path, json=deposit, headers=headers)
        payload = transfer(source, target, 35)
        first_transfer = client.post("/transfers", json=payload, headers=headers)
        assert (first_deposit.status_code, first_transfer.status_code) == (200, 201)

    with TestClient(create_app(path)) as client:
        for route, body, original in [
            (deposit_path, deposit, first_deposit),
            ("/transfers", payload, first_transfer),
        ]:
            replay = client.post(route, json=body, headers=headers)
            assert (replay.status_code, replay.content) == (original.status_code, original.content)
        assert client.post(
            "/transfers", json=transfer(source, target, 36), headers=headers
        ).status_code == 409
        assert (balance(client, source), balance(client, target)) == (65, 35)


def test_concurrent_transfers_conserve_money(client: TestClient) -> None:
    source, target = account(client), account(client)
    fund(client, source, 100)
    payload = transfer(source, target, 10)

    def send(_: int) -> int:
        return client.post("/transfers", json=payload).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(send, range(20)))

    assert sorted(statuses) == [201] * 10 + [400] * 10
    assert (balance(client, source), balance(client, target)) == (0, 100)
