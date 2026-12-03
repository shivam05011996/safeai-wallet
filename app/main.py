import json
import os
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .db import Database

MAX_PAISE = 2**63 - 1
IdempotencyKey = Annotated[str | None, Header(min_length=1, max_length=255)]


class Deposit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor: Annotated[int, Field(strict=True, gt=0, le=MAX_PAISE)]


class Transfer(Deposit):
    source_account_id: UUID
    target_account_id: UUID


class Account(BaseModel):
    id: UUID
    balance_minor: int


def balance(connection: sqlite3.Connection, account_id: UUID) -> int:
    row = connection.execute(
        "SELECT balance_minor FROM accounts WHERE id = ?", (str(account_id),)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Account not found")
    return row["balance_minor"]


def credit(connection: sqlite3.Connection, account_id: UUID, amount: int) -> None:
    updated = connection.execute(
        "UPDATE accounts SET balance_minor = balance_minor + ? WHERE id = ? AND balance_minor <= ?",
        (amount, str(account_id), MAX_PAISE - amount),
    )
    if updated.rowcount != 1:
        raise HTTPException(400, "Balance would overflow")


def create_app(path: Path) -> FastAPI:
    database = Database(path)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        database.initialize()
        yield

    api = FastAPI(title="Wallet", lifespan=lifespan)

    @api.exception_handler(sqlite3.OperationalError)
    async def database_error(_: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise exc
        return JSONResponse({"detail": "Database busy"}, status_code=503)

    def mutate(
        operation: str,
        key: str | None,
        payload: str,
        status: int,
        apply: Callable[[sqlite3.Connection], BaseModel],
    ) -> Response:
        with database.write() as connection:
            if key is not None:
                previous = connection.execute(
                    "SELECT payload, status, body FROM idempotency_keys WHERE operation = ? AND key = ?",
                    (operation, key),
                ).fetchone()
                if previous is not None:
                    if previous["payload"] != payload:
                        raise HTTPException(409, "Idempotency key reused with a different payload")
                    return Response(previous["body"], previous["status"], media_type="application/json")

            body = apply(connection).model_dump_json()
            if key is not None:
                connection.execute(
                    "INSERT INTO idempotency_keys VALUES (?, ?, ?, ?, ?)",
                    (operation, key, payload, status, body),
                )
            return Response(body, status, media_type="application/json")

    @api.post("/accounts", status_code=201)
    def create_account() -> Account:
        account_id = uuid4()
        with database.write() as connection:
            connection.execute("INSERT INTO accounts (id) VALUES (?)", (str(account_id),))
        return Account(id=account_id, balance_minor=0)

    @api.get("/accounts/{account_id}")
    def get_account(account_id: UUID) -> Account:
        with closing(database.connect()) as connection:
            return Account(id=account_id, balance_minor=balance(connection, account_id))

    @api.post("/accounts/{account_id}/deposit", response_model=Account)
    def deposit(account_id: UUID, request: Deposit, idempotency_key: IdempotencyKey = None) -> Response:
        def apply(connection: sqlite3.Connection) -> Account:
            current = balance(connection, account_id)
            credit(connection, account_id, request.amount_minor)
            return Account(id=account_id, balance_minor=current + request.amount_minor)

        payload = json.dumps([str(account_id), request.amount_minor])
        return mutate("deposit", idempotency_key, payload, 200, apply)

    @api.post("/transfers", status_code=201, response_model=Transfer)
    def transfer(request: Transfer, idempotency_key: IdempotencyKey = None) -> Response:
        if request.source_account_id == request.target_account_id:
            raise HTTPException(422, "Source and target accounts must differ")

        def apply(connection: sqlite3.Connection) -> Transfer:
            balance(connection, request.source_account_id)
            balance(connection, request.target_account_id)
            debited = connection.execute(
                "UPDATE accounts SET balance_minor = balance_minor - ? WHERE id = ? AND balance_minor >= ?",
                (request.amount_minor, str(request.source_account_id), request.amount_minor),
            )
            if debited.rowcount != 1:
                raise HTTPException(400, "Insufficient funds")
            credit(connection, request.target_account_id, request.amount_minor)
            return request

        return mutate("transfer", idempotency_key, request.model_dump_json(), 201, apply)

    return api


app = create_app(Path(os.environ.get("WALLET_DB", "paise-wallet.sqlite3")))
