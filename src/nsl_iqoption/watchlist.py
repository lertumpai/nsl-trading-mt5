"""Account-scoped watchlist settings stored alongside the order journal."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .market_data import PriceKey
from .models import Product

WATCH_TIMEFRAME = 60


@dataclass(frozen=True)
class WatchItem:
    active_id: str
    product: Product
    symbol: str

    @property
    def key(self) -> tuple[str, Product]:
        return self.active_id, self.product

    @property
    def price_key(self) -> PriceKey:
        return self.active_id, WATCH_TIMEFRAME


class WatchStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=10)
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS watchlist (
                user_id TEXT NOT NULL, active_id TEXT NOT NULL, product TEXT NOT NULL,
                symbol TEXT NOT NULL, PRIMARY KEY (user_id, active_id, product)
            )"""
        )

    def list(self, user_id: str) -> tuple[WatchItem, ...]:
        rows = self._db.execute(
            "SELECT active_id, product, symbol FROM watchlist WHERE user_id=? ORDER BY rowid",
            (user_id,),
        )
        return tuple(
            WatchItem(active_id, Product(product), symbol) for active_id, product, symbol in rows
        )

    def add(self, user_id: str, item: WatchItem) -> None:
        with self._db:
            self._db.execute(
                """INSERT INTO watchlist (user_id, active_id, product, symbol) VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, active_id, product) DO UPDATE SET symbol=excluded.symbol""",
                (user_id, item.active_id, item.product, item.symbol),
            )

    def remove(self, user_id: str, key: tuple[str, Product]) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM watchlist WHERE user_id=? AND active_id=? AND product=?",
                (user_id, *key),
            )

    def close(self) -> None:
        self._db.close()
