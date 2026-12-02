from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_MINOR = 2**63 - 1
Amount = Annotated[int, Field(strict=True, gt=0, le=MAX_MINOR)]


class Currency(StrEnum):
    INR = "INR"
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    JPY = "JPY"


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(RequestModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Session(BaseModel):
    user_id: UUID
    username: str
    token: str


class CreateAccount(RequestModel):
    currency: Currency = Currency.INR


class Deposit(RequestModel):
    amount_minor: Amount


class CreateTransfer(Deposit):
    source_account_id: UUID
    target_account_id: UUID

    @model_validator(mode="after")
    def distinct_accounts(self) -> Self:
        if self.source_account_id == self.target_account_id:
            raise ValueError("Source and target accounts must differ")
        return self


class Account(BaseModel):
    id: UUID
    currency: Currency
    balance_minor: int


class OwnedAccount(Account):
    owner_id: UUID | None = Field(exclude=True)


class Transfer(BaseModel):
    id: UUID
    source_account_id: UUID
    target_account_id: UUID
    source_currency: Currency
    target_currency: Currency
    debited_minor: int
    credited_minor: int
    fx_path: list[Currency]
    effective_rate: str
