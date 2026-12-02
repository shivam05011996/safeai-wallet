import json
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Security
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import Database, Outcome, RequestKey, account, credit, replay
from .fx_graph import FXCache, FXGraph
from .models import MAX_MINOR, Account, CreateAccount, CreateTransfer, Deposit, Login, Session, Transfer

IdempotencyKey = Annotated[str | None, Header(min_length=1, max_length=255)]
MISSING_ACCOUNT = "Account not found"
FORBIDDEN = "Account is not owned by the caller"
UNASSIGNED_TARGET = "Target account has no owner"
bearer = HTTPBearer(auto_error=False)


def error(status: int, detail: str) -> Outcome:
    return Outcome(status, json.dumps({"detail": detail}, separators=(",", ":")))


def response(outcome: Outcome) -> Response:
    return Response(outcome.body, status_code=outcome.status, media_type="application/json")


def execute_transfer(
    connection: sqlite3.Connection, request: CreateTransfer, graph: FXGraph, owner_id: UUID
) -> Outcome:
    source = account(connection, request.source_account_id)
    target = account(connection, request.target_account_id)
    if source is None:
        return error(404, MISSING_ACCOUNT)
    if source.owner_id != owner_id:
        return error(403, FORBIDDEN)
    if target is None:
        return error(404, MISSING_ACCOUNT)
    if target.owner_id is None:
        return error(403, UNASSIGNED_TARGET)
    if source.balance_minor < request.amount_minor:
        return error(400, "Insufficient funds")

    conversion = graph.convert(source.currency, target.currency, request.amount_minor)
    if conversion is None:
        return error(400, "No FX path between account currencies")
    if conversion.credited_minor == 0:
        return error(400, "Converted amount rounds to zero")
    if conversion.credited_minor > MAX_MINOR - target.balance_minor:
        return error(400, "Destination balance would overflow")

    debit = connection.execute(
        "UPDATE accounts SET balance_minor=balance_minor-? WHERE id=? AND balance_minor>=?",
        (request.amount_minor, str(source.id), request.amount_minor),
    )
    if debit.rowcount != 1:
        return error(400, "Insufficient funds")
    if not credit(connection, target.id, conversion.credited_minor):
        raise RuntimeError("Destination balance changed within the write transaction")

    transfer = Transfer(
        id=uuid4(),
        source_account_id=source.id,
        target_account_id=target.id,
        source_currency=source.currency,
        target_currency=target.currency,
        debited_minor=request.amount_minor,
        credited_minor=conversion.credited_minor,
        fx_path=conversion.path,
        effective_rate=format(conversion.rate, "f"),
    )
    connection.execute(
        """INSERT INTO transfers (
            id, source_account_id, target_account_id, source_currency, target_currency,
            debited_minor, credited_minor, fx_path, effective_rate
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(transfer.id), str(source.id), str(target.id), source.currency, target.currency,
         transfer.debited_minor, transfer.credited_minor, json.dumps(transfer.fx_path),
         transfer.effective_rate),
    )
    return Outcome.model(201, transfer)


def create_app(db_path: Path, fx: FXCache | None = None, *, busy_timeout: float = 5.0) -> FastAPI:
    database = Database(db_path, busy_timeout)
    cache = fx if fx is not None else FXCache()
    same_currency_graph = FXGraph({})

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        database.initialize()
        yield

    api = FastAPI(title="Multi-Currency Wallet", lifespan=lifespan)

    @api.exception_handler(sqlite3.OperationalError)
    async def database_error(_: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise exc
        return JSONResponse({"detail": "Database busy"}, status_code=503,
                            headers={"Retry-After": "1"})

    def authenticate(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
    ) -> UUID:
        if credentials is not None:
            with database.connect() as connection:
                row = connection.execute(
                    "SELECT id FROM users WHERE token=?", (credentials.credentials,)
                ).fetchone()
            if row is not None:
                return UUID(row["id"])
        raise HTTPException(401, "Invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})

    AuthenticatedUser = Annotated[UUID, Depends(authenticate)]

    @api.post("/auth/login", response_model=Session, responses={201: {"model": Session}})
    def login(request: Login, http_response: Response) -> Session:
        http_response.headers["Cache-Control"] = "no-store"
        with database.write() as connection:
            existing = connection.execute(
                "SELECT id AS user_id, username, token FROM users WHERE username=?",
                (request.username,),
            ).fetchone()
            if existing is not None:
                return Session.model_validate(dict(existing))

            session = Session(user_id=uuid4(), username=request.username, token=token_urlsafe(32))
            connection.execute(
                "INSERT INTO users (id, username, token) VALUES (?, ?, ?)",
                (str(session.user_id), session.username, session.token),
            )
            http_response.status_code = 201
            return session

    @api.post("/accounts", status_code=201)
    def create_account(
        owner_id: AuthenticatedUser, request: CreateAccount = CreateAccount()
    ) -> Account:
        created = Account(id=uuid4(), currency=request.currency, balance_minor=0)
        with database.write() as connection:
            connection.execute(
                "INSERT INTO accounts (id, owner_id, currency) VALUES (?, ?, ?)",
                (str(created.id), str(owner_id), created.currency),
            )
        return created

    @api.get("/accounts/{account_id}")
    def get_account(account_id: UUID, owner_id: AuthenticatedUser) -> Account:
        with database.connect() as connection:
            found = account(connection, account_id)
        if found is None:
            raise HTTPException(404, MISSING_ACCOUNT)
        if found.owner_id != owner_id:
            raise HTTPException(403, FORBIDDEN)
        return found

    @api.post("/accounts/{account_id}/deposit", response_model=Account)
    def deposit(
        account_id: UUID,
        request: Deposit,
        owner_id: AuthenticatedUser,
        idempotency_key: IdempotencyKey = None,
    ) -> Response:
        key = None
        if idempotency_key is not None:
            key = RequestKey(owner_id, "deposit", idempotency_key, f"{account_id}:{request.amount_minor}")

        def apply(connection: sqlite3.Connection) -> Outcome:
            found = account(connection, account_id)
            if found is None:
                return error(404, MISSING_ACCOUNT)
            if found.owner_id != owner_id:
                return error(403, FORBIDDEN)
            if not credit(connection, account_id, request.amount_minor):
                return error(400, "Account balance would overflow")
            connection.execute(
                "INSERT INTO deposits (account_id, amount_minor) VALUES (?, ?)",
                (str(account_id), request.amount_minor),
            )
            found.balance_minor += request.amount_minor
            return Outcome.model(200, found)

        return response(database.mutate(key, apply))

    @api.post("/transfers", status_code=201, response_model=Transfer)
    def transfer(
        request: CreateTransfer,
        owner_id: AuthenticatedUser,
        idempotency_key: IdempotencyKey = None,
    ) -> Response:
        key = None
        if idempotency_key is not None:
            key = RequestKey(owner_id, "transfer", idempotency_key, request.model_dump_json())
        with database.connect() as connection:
            existing = replay(connection, key)
            if existing is not None:
                return response(existing)
            source = account(connection, request.source_account_id)
            if source is None:
                return response(error(404, MISSING_ACCOUNT))
            if source.owner_id != owner_id:
                return response(error(403, FORBIDDEN))
            target = account(connection, request.target_account_id)
        if target is None:
            return response(error(404, MISSING_ACCOUNT))
        if target.owner_id is None:
            return response(error(403, UNASSIGNED_TARGET))
        graph = same_currency_graph if source.currency == target.currency else cache.snapshot()
        return response(database.mutate(
            key, lambda connection: execute_transfer(connection, request, graph, owner_id)
        ))

    return api


app = create_app(Path(os.environ.get("WALLET_DB", "wallet.sqlite3")))
