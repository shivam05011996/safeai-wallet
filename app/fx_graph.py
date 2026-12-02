import logging
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from threading import Lock

import httpx

from .models import Currency

EXPONENTS = {currency: 0 if currency == Currency.JPY else 2 for currency in Currency}
Rates = Mapping[tuple[Currency, Currency], Decimal]
FALLBACK_RATES: Rates = {
    (Currency.INR, Currency.USD): Decimal("0.012"),
    (Currency.USD, Currency.INR): Decimal("83"),
    (Currency.USD, Currency.EUR): Decimal("0.92"),
    (Currency.EUR, Currency.USD): Decimal("1.08"),
    (Currency.USD, Currency.GBP): Decimal("0.79"),
    (Currency.GBP, Currency.USD): Decimal("1.26"),
    (Currency.USD, Currency.JPY): Decimal("150"),
    (Currency.JPY, Currency.USD): Decimal("0.0066"),
}
logger = logging.getLogger(__name__)


def fetch_rates() -> Rates:
    def fetch_base(base: Currency) -> dict[tuple[Currency, Currency], Decimal]:
        quotes = ",".join(currency for currency in Currency if currency != base)
        response = httpx.get(
            "https://api.frankfurter.dev/v2/rates",
            params={"base": base, "quotes": quotes},
            timeout=2.0,
        )
        response.raise_for_status()
        rows = response.json(parse_float=Decimal)
        if not isinstance(rows, list):
            raise ValueError("Expected a list of rates")
        return {
            (Currency(row["base"]), Currency(row["quote"])): Decimal(row["rate"])
            for row in rows
        }

    rates: dict[tuple[Currency, Currency], Decimal] = {}
    with ThreadPoolExecutor(max_workers=len(Currency)) as pool:
        for base_rates in pool.map(fetch_base, Currency):
            rates.update(base_rates)
    return rates


@dataclass(frozen=True)
class Conversion:
    path: list[Currency]
    rate: Decimal
    credited_minor: int


class FXGraph:
    def __init__(self, rates: Rates) -> None:
        self.edges: dict[Currency, dict[Currency, Decimal]] = {
            currency: {} for currency in Currency
        }
        for (source, target), rate in rates.items():
            if not rate.is_finite() or rate <= 0:
                raise ValueError("FX rates must be positive and finite")
            self.edges[source][target] = rate

    def convert(self, source: Currency, target: Currency, amount: int) -> Conversion | None:
        queue: deque[list[Currency]] = deque([[source]])
        visited = {source}
        while queue:
            path = queue.popleft()
            current = path[-1]
            if current == target:
                rates = [self.edges[a][b] for a, b in zip(path, path[1:])]
                with localcontext() as context:
                    context.prec = len(str(amount)) + sum(len(r.as_tuple().digits) for r in rates)
                    rate = Decimal(1)
                    for edge_rate in rates:
                        rate *= edge_rate
                    scaled = (Decimal(amount) * rate).scaleb(EXPONENTS[target] - EXPONENTS[source])
                    credited = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
                return Conversion(path, rate, credited)
            for neighbor in sorted(self.edges[current]):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append([*path, neighbor])
        return None


class FXCache:
    def __init__(
        self,
        fetch: Callable[[], Rates] = fetch_rates,
        fallback: Rates = FALLBACK_RATES,
        ttl: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.fetch = fetch
        self.fallback = FXGraph(fallback)
        self.ttl = ttl
        self.clock = clock
        self.lock = Lock()
        self.graph = self.fallback
        self.expires_at = float("-inf")

    def snapshot(self) -> FXGraph:
        with self.lock:
            if self.clock() >= self.expires_at:
                try:
                    rates = self.fetch()
                    if not rates:
                        raise ValueError("Empty FX snapshot")
                    self.graph = FXGraph(rates)
                except (httpx.HTTPError, ArithmeticError, ValueError, TypeError, KeyError) as exc:
                    logger.warning("FX refresh failed, using fallback rates (%s)", type(exc).__name__)
                    self.graph = self.fallback
                self.expires_at = self.clock() + self.ttl
            return self.graph
