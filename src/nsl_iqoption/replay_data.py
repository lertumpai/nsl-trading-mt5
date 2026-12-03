"""Local candle, quote and product recordings for offline Replay."""

import json
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

from .market_data import PriceKey, recorded_series
from .models import CandleSeries, Product, Symbol
from .plans import PlanSettings
from .protocol import decimal, dumps, identifier


@dataclass(frozen=True)
class MarketRecording:
    active_id: str
    symbol: str
    product: Product
    windows: tuple[Symbol, ...]

    @property
    def key(self) -> tuple[str, str, Product]:
        return self.active_id, self.symbol, self.product

    @property
    def expiries(self) -> tuple[int, ...]:
        return tuple(
            sorted({value // 60 for window in self.windows for value in window.expiration_seconds})
        )

    def at(self, timestamp: int) -> Symbol | None:
        return next(
            (w for w in self.windows if any(a <= timestamp < b for a, b in w.schedule)), None
        )


@dataclass(frozen=True)
class ReplayDataset:
    dataset_id: str
    name: str
    synthetic: bool
    series: dict[PriceKey, CandleSeries]
    markets: tuple[MarketRecording, ...]
    quotes: dict[str, dict[int, Decimal]]
    start: int
    end: int
    news_events: tuple[int, ...] | None = None

    @classmethod
    def from_broker(
        cls, series: CandleSeries, symbol: Symbol, *, contiguous_schedule: bool = False
    ) -> "ReplayDataset":
        candles = tuple(candle for candle in series.candles if candle.end <= series.server_time)
        if len(candles) < 2:
            raise ValueError("IQ Option returned too few closed candles for Replay.")
        sealed = replace(series, candles=candles)
        # The broker returns candles, but supplies only current product metadata.
        # Apply it as a simulation assumption over the recorded historical interval.
        intervals = [(candles[0].start, candles[-1].end)]
        if contiguous_schedule:
            intervals = []
            for candle in candles:
                if intervals and intervals[-1][1] == candle.start:
                    intervals[-1] = intervals[-1][0], candle.end
                else:
                    intervals.append((candle.start, candle.end))
        simulated = replace(
            symbol,
            enabled=True,
            suspended=False,
            schedule=tuple(intervals),
        )
        market = MarketRecording(symbol.active_id, symbol.symbol, symbol.product, (simulated,))
        digest = sha256(
            dumps({"candles": asdict(sealed), "product": asdict(simulated)}).encode()
        ).hexdigest()
        return cls(
            digest,
            "IQ Option candles · current product settings assumed",
            False,
            {(series.active_id, series.timeframe): sealed},
            (market,),
            {},
            candles[0].end,
            candles[-1].end,
        )

    @classmethod
    def load(cls, path: Path | None = None) -> "ReplayDataset":
        source = (
            path if path is not None else files("nsl_iqoption").joinpath("data", "replay-demo.json")
        )
        with source.open("rb") as stream:
            raw = stream.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError("Replay recordings must be smaller than 8 MB.")
        data = json.loads(raw, parse_float=Decimal)
        series = recorded_series(data)
        markets = tuple(_market(record) for record in data["instruments"])
        if not markets or len({market.key for market in markets}) != len(markets):
            raise ValueError("Record each instrument and product once.")
        if any(not any(key[0] == market.active_id for key in series) for market in markets):
            raise ValueError("Every recorded instrument needs at least one candle series.")
        closes = [
            c.end
            for window in series.values()
            for c in window.candles
            if c.end <= window.server_time
        ]
        if len(closes) < 2 or min(closes) == max(closes):
            raise ValueError("The recording has no usable replay interval.")
        quotes = {}
        for active, points in data.get("quotes", {}).items():
            prices = {}
            for at, price in points:
                value = decimal(price)
                if type(at) is not int or at <= 0 or at in prices or value <= 0:
                    raise ValueError("Quotes need unique positive timestamps and positive prices.")
                prices[at] = value
            quotes[identifier(active)] = prices
        news = data.get("news_events")
        if news is not None and (
            not isinstance(news, list) or any(type(at) is not int or at <= 0 for at in news)
        ):
            raise ValueError("Recorded news events need positive Unix timestamps.")
        return cls(
            sha256(raw).hexdigest(),
            data["source"],
            data.get("synthetic", False) is True,
            series,
            markets,
            quotes,
            min(closes),
            max(closes),
            tuple(sorted(set(news))) if news is not None else None,
        )

    def supports(self, plan: PlanSettings) -> bool:
        return (plan.active_id, plan.timeframe) in self.series and any(
            market.key == plan.market_key for market in self.markets
        )


def _market(record: dict) -> MarketRecording:
    active = identifier(record["active_id"])
    name = record["symbol"]
    product = Product(record["product"])
    windows = []
    last_end = 0
    for window in record.get("windows", []):
        start, end = window["from"], window["to"]
        opened = window.get("open", True)
        cutoff, expiries = window.get("purchase_cutoff"), window.get("expiry_minutes", [])
        if opened is not None and type(opened) is not bool:
            raise ValueError("The recorded market status must be true, false or null.")
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 < start < end
            or start < last_end
        ):
            raise ValueError("Market windows must be ordered and must not overlap.")
        if cutoff is not None and (type(cutoff) is not int or cutoff < 0):
            raise ValueError("Purchase cutoff must be a nonnegative number of seconds.")
        if any(type(minutes) is not int or minutes <= 0 for minutes in expiries):
            raise ValueError("Recorded expiry options must be positive whole minutes.")
        payout = decimal(window.get("payout_percent"), optional=True)
        if payout is not None and not 0 <= payout <= 100:
            raise ValueError("Recorded payout must be between 0% and 100%.")
        windows.append(
            Symbol(
                active,
                name,
                name,
                product,
                bool(record.get("otc", False)) or name.upper().endswith("-OTC"),
                opened,
                False,
                ((start, end),),
                tuple(m * 60 for m in expiries) if cutoff is not None else (),
                cutoff or 0,
                payout,
                None,
                None,
            )
        )
        last_end = end
    return MarketRecording(active, name, product, tuple(windows))
