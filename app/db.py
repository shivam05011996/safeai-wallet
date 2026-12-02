import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel

from .models import MAX_MINOR, OwnedAccount

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    currency TEXT NOT NULL,
    balance_minor INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(balance_minor) = 'integer' AND balance_minor >= 0)
);
CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS transfers (
    id TEXT PRIMARY KEY,
    source_account_id TEXT NOT NULL REFERENCES accounts(id),
    target_account_id TEXT NOT NULL REFERENCES accounts(id),
    source_currency TEXT NOT NULL,
    target_currency TEXT NOT NULL,
    debited_minor INTEGER NOT NULL CHECK (debited_minor > 0),
    credited_minor INTEGER NOT NULL CHECK (credited_minor > 0),
    fx_path TEXT NOT NULL,
    effective_rate TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (source_account_id != target_account_id)
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (scope, key)
);
"""


@dataclass(frozen=True)
class Outcome:
    status: int
    body: str

    @classmethod
    def model(cls, status: int, model: BaseModel) -> "Outcome":
        return cls(status, model.model_dump_json())


@dataclass(frozen=True)
class RequestKey:
    owner_id: UUID
    operation: str
    key: str
    fingerprint: str

    @property
    def scope(self) -> str:
        return f"{self.owner_id}:{self.operation}"


class Database:
    def __init__(self, path: Path, timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, isolation_level=None, timeout=self.timeout)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=NORMAL")
            yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        with self.write() as connection:
            for statement in SCHEMA.strip().rstrip(";").split(";"):
                connection.execute(statement)
            columns = connection.execute("PRAGMA table_info(accounts)")
            if all(column["name"] != "owner_id" for column in columns):
                connection.execute("ALTER TABLE accounts ADD COLUMN owner_id TEXT REFERENCES users(id)")

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def mutate(
        self,
        request_key: RequestKey | None,
        operation: Callable[[sqlite3.Connection], Outcome],
    ) -> Outcome:
        with self.write() as connection:
            existing = replay(connection, request_key)
            if existing is not None:
                return existing
            result = operation(connection)
            if request_key is not None and result.status in {200, 201, 400}:
                connection.execute(
                    "INSERT INTO idempotency_keys VALUES (?, ?, ?, ?, ?)",
                    (request_key.scope, request_key.key, request_key.fingerprint,
                     result.status, result.body),
                )
            return result


def replay(connection: sqlite3.Connection, request_key: RequestKey | None) -> Outcome | None:
    if request_key is None:
        return None
    row = connection.execute(
        "SELECT fingerprint, status, body FROM idempotency_keys WHERE scope=? AND key=?",
        (request_key.scope, request_key.key),
    ).fetchone()
    if row is None:
        return None
    if row["fingerprint"] != request_key.fingerprint:
        return Outcome(409, '{"detail":"Idempotency key reused with a different payload"}')
    return Outcome(row["status"], row["body"])


def account(connection: sqlite3.Connection, account_id: UUID) -> OwnedAccount | None:
    row = connection.execute(
        "SELECT id, owner_id, currency, balance_minor FROM accounts WHERE id=?", (str(account_id),)
    ).fetchone()
    return OwnedAccount.model_validate(dict(row)) if row is not None else None


def credit(connection: sqlite3.Connection, account_id: UUID, amount: int) -> bool:
    if amount > MAX_MINOR:
        return False
    result = connection.execute(
        "UPDATE accounts SET balance_minor=balance_minor+? WHERE id=? AND balance_minor<=?",
        (amount, str(account_id), MAX_MINOR - amount),
    )
    return result.rowcount == 1
