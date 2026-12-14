"""
Export ~3 years of daily closes, in EUR, to data/prices.json.

The web app's Correlation page turns these into log returns, a correlation
matrix and the risk figures built on it, so every series is in the investor's
currency: a USD stock's EUR return is what the portfolio actually lives through,
FX included.

Sources, all keyless and best-effort:
  nasdaq     api.nasdaq.com daily history for US listings, by ticker, in USD.
  justetf    www.justetf.com chart API, by ISIN, in EUR — every UCITS ETF and
             most large European stocks.
  euronext   live.euronext.com CSV download, by ISIN, for Euronext listings
             justETF doesn't carry (Paris, Amsterdam, Milan, …).
  coinbase   api.exchange.coinbase.com daily candles for the Revolut crypto,
             quoted straight in EUR.
  ecb        api.frankfurter.dev (ECB reference rates) to convert non-EUR closes.

Yahoo would be the usual pick but rate-limits keyless clients to the point of
uselessness, and onvista's WAF blocks an IP for hours after a handful of
requests, so neither is used.

The ISIN comes from positions.json, or from taxes.json's trades for exports that
predate the field.

A `benchmark` series rides along for the Holdings return chart's "vs index"
line: Vanguard FTSE Global All-Cap Acc (VALL). It only listed in August 2026,
so the years before are Vanguard FTSE All-World Acc (VWCE) — same provider,
same methodology minus the small caps — chain-linked on VALL's first close.

A series that fails to download keeps the previous run's copy, so one flaky
request never empties the page.

Requests to each host are spaced MIN_INTERVAL apart, and after a host's first
429 the run sends it nothing more: retrying from a rate-limited IP only keeps
the limit in place.

Like marketcaps.py, the web app's dev server runs this with
--max-age-hours, so it exits before its first request unless the export is stale
or a holding is new.

Usage:
  plout prices [--output-dir DIR] [--max-age-hours 12]
"""

import argparse
import json
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

from plout.config import PROJECT_ROOT
from plout.exporters.marketcaps import BROWSER_HEADERS, US_EXCHANGES, _read_json

OUT_NAME = "prices.json"

# Three years of returns is the paper's look-back (T); the extra month makes
# sure the window still starts full after holidays and the first return lost.
HISTORY_DAYS = 3 * 365 + 30

# DEGIRO `productType` values with no price series worth correlating.
SKIP_TYPES = {"CURRENCY", "INDEX", "FUTURE"}

NASDAQ_HISTORY_URL = "https://api.nasdaq.com/api/quote/{symbol}/historical"
JUSTETF_CHART_URL = "https://www.justetf.com/api/etfs/{isin}/performance-chart"
EURONEXT_SEARCH_URL = "https://live.euronext.com/en/instrumentSearch/searchJSON"
EURONEXT_HISTORY_URL = (
    "https://live.euronext.com/en/ajax/AwlHistoricalPrice/getFullDownloadAjax/{isin}-{mic}"
)
MIN_INTERVAL = 1.0  # seconds between two requests to the same host
COINBASE_CANDLES_URL = "https://api.exchange.coinbase.com/products/{pair}/candles"
COINBASE_MAX_CANDLES = 300  # per request, so a 3-year series takes four
ECB_URL = "https://api.frankfurter.dev/v1/{start}..{end}"

# Euronext market codes → (venue name, quote currency).
EURONEXT_MARKETS = {
    "XPAR": ("Euronext Paris", "EUR"),
    "XAMS": ("Euronext Amsterdam", "EUR"),
    "XBRU": ("Euronext Brussels", "EUR"),
    "XLIS": ("Euronext Lisbon", "EUR"),
    "XMSM": ("Euronext Dublin", "EUR"),
    "MTAA": ("Euronext Milan", "EUR"),
    "ETFP": ("Euronext Milan ETFplus", "EUR"),
}
# DEGIRO exchange short name → the Euronext market it is.
EURONEXT_BY_EXCHANGE = {
    "EPA": "XPAR", "PAR": "XPAR", "EAM": "XAMS", "AMS": "XAMS", "EBR": "XBRU",
    "BRU": "XBRU", "ELI": "XLIS", "LIS": "XLIS", "ISE": "XMSM", "MIL": "MTAA",
    "BIT": "MTAA",
}

# The yardstick for the return chart, and the proxy that stands in for it
# before it listed. Both are accumulating, so their closes are total return.
BENCHMARK = {"symbol": "VALL", "name": "Vanguard FTSE Global All-Cap UCITS ETF (Acc)", "isin": "IE000VAHT5T0"}
BENCHMARK_PROXY = {"symbol": "VWCE", "name": "Vanguard FTSE All-World UCITS ETF (Acc)", "isin": "IE00BK5BQT80"}

# Quote currencies some venues use for minor units; closes are divided by 100.
MINOR_UNITS = {"GBX": "GBP", "GBp": "GBP", "ZAc": "ZAR", "ILA": "ILS"}


@dataclass
class Target:
    """One holding to price, under the symbol the web app calls it by."""

    symbol: str
    source: str  # "listed" (Nasdaq / justETF / Euronext) | "coinbase"
    isin: str | None = None
    exchange: str | None = None
    currency: str | None = None


# ── Symbol collection ──────────────────────────────────────────────────────────

def collect_targets(out_dir: Path) -> list[Target]:
    """Every holding in positions.json and revolut.json that has a price."""
    targets: list[Target] = []

    # Older positions.json files carry no ISIN; the tax export records it per
    # trade, keyed by the same DEGIRO product id.
    taxes = _read_json(out_dir / "taxes.json") or {}
    isin_by_product = {
        str(t["productId"]): t["isin"]
        for t in taxes.get("trades", [])
        if t.get("productId") and t.get("isin")
    }

    positions = _read_json(out_dir / "positions.json") or {}
    for position in positions.get("positions", []):
        symbol = position.get("symbol")
        if not symbol:
            continue
        if (position.get("productType") or "").upper() in SKIP_TYPES:
            continue
        targets.append(
            Target(
                symbol=symbol,
                source="listed",
                isin=position.get("isin") or isin_by_product.get(str(position.get("id"))),
                exchange=(position.get("exchange") or "").upper() or None,
                currency=position.get("currency"),
            )
        )

    revolut = _read_json(out_dir / "revolut.json") or {}
    for position in revolut.get("positions", []):
        symbol = position.get("symbol")
        if symbol:
            # The Revolut exporter only ever captures crypto.
            targets.append(Target(symbol=symbol, source="coinbase"))

    return targets


# ── Listed products ────────────────────────────────────────────────────────────
#
# Each fetcher returns {dates, closes, currency, market, ref?}, or None when the
# source doesn't know the product.

def _sorted(by_date: dict[str, float]) -> tuple[list[str], list[float]]:
    dates = sorted(by_date)
    return dates, [by_date[d] for d in dates]


def _number(text: str) -> float | None:
    text = (text or "").replace("$", "").replace(",", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def parse_nasdaq(payload: dict) -> tuple[list[str], list[float]]:
    """(dates, closes) from a Nasdaq historical response (rows newest first,
    dates MM/DD/YYYY, closes like "$1,234.56")."""
    rows = (((payload or {}).get("data") or {}).get("tradesTable") or {}).get("rows") or []
    by_date: dict[str, float] = {}
    for row in rows:
        close = _number(row.get("close"))
        try:
            day = datetime.strptime(row.get("date") or "", "%m/%d/%Y").date()
        except ValueError:
            continue
        if close is not None:
            by_date[day.isoformat()] = close
    return _sorted(by_date)


def fetch_nasdaq(session: requests.Session, target: Target, start: date, end: date) -> dict | None:
    """The US home listing in USD, by ticker. ETFs live under another asset class."""
    for asset_class in ("stocks", "etf"):
        resp = session.get(
            NASDAQ_HISTORY_URL.format(symbol=target.symbol),
            params={
                "assetclass": asset_class,
                "fromdate": start.isoformat(),
                "todate": end.isoformat(),
                "limit": 9999,
            },
            timeout=30,
        )
        resp.raise_for_status()
        dates, closes = parse_nasdaq(resp.json())
        if dates:
            return {"dates": dates, "closes": closes, "currency": "USD", "market": "Nasdaq", "provider": "nasdaq"}
    return None


def parse_justetf(payload: dict) -> tuple[list[str], list[float]]:
    """(dates, closes) from a justETF performance chart.

    The series has a point for every calendar day, weekends carried forward
    from Friday; those are dropped so a weekend never counts as a flat session.
    """
    by_date: dict[str, float] = {}
    for point in (payload or {}).get("series") or []:
        day, value = point.get("date"), (point.get("value") or {}).get("raw")
        if not day or value is None:
            continue
        if date.fromisoformat(day).weekday() >= 5:
            continue
        by_date[day] = float(value)
    return _sorted(by_date)


def fetch_justetf(session: requests.Session, target: Target, start: date, end: date) -> dict | None:
    """Daily closes in EUR by ISIN. 404 means justETF doesn't carry it."""
    resp = session.get(
        JUSTETF_CHART_URL.format(isin=target.isin),
        params={
            "locale": "en",
            "currency": "EUR",
            "valuesType": "MARKET_VALUE",
            "reduceData": "false",
            "includeDividends": "false",
            "dateFrom": start.isoformat(),
            "dateTo": end.isoformat(),
        },
        timeout=30,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    dates, closes = parse_justetf(resp.json())
    if not dates:
        return None
    return {"dates": dates, "closes": closes, "currency": "EUR", "market": "justETF", "provider": "justetf"}


def pick_euronext_market(results: list[dict], isin: str, exchange: str | None) -> str | None:
    """The Euronext market to price an ISIN off: DEGIRO's own venue when it is
    a Euronext one, else the first regulated listing the search returns."""
    mics = [r.get("mic") for r in results if r.get("isin") == isin and r.get("mic") in EURONEXT_MARKETS]
    preferred = EURONEXT_BY_EXCHANGE.get(exchange or "")
    if preferred in mics:
        return preferred
    return mics[0] if mics else None


def parse_euronext_csv(text: str) -> tuple[list[str], list[float]]:
    """(dates, closes) from Euronext's historical CSV: a few title lines, then
    a `Date;…;Close;…` header and rows dated DD/MM/YYYY."""
    lines = text.lstrip("\ufeff").splitlines()
    header_at = next((i for i, line in enumerate(lines) if line.startswith("Date;")), None)
    if header_at is None:
        return [], []
    header = [h.strip('"') for h in lines[header_at].split(";")]
    if "Close" not in header:
        return [], []
    col = header.index("Close")
    by_date: dict[str, float] = {}
    for line in lines[header_at + 1 :]:
        cells = line.split(";")
        if len(cells) <= col:
            continue
        try:
            day = datetime.strptime(cells[0].strip('"'), "%d/%m/%Y").date()
        except ValueError:
            continue
        close = _number(cells[col].strip('"'))
        if close is not None:
            by_date[day.isoformat()] = close
    return _sorted(by_date)


def fetch_euronext(
    session: requests.Session, target: Target, start: date, end: date, mic: str | None = None
) -> dict | None:
    if mic is None:
        resp = session.get(EURONEXT_SEARCH_URL, params={"q": target.isin}, timeout=20)
        resp.raise_for_status()
        mic = pick_euronext_market(resp.json() or [], target.isin, target.exchange)
        if mic is None:
            return None
    resp = session.get(
        EURONEXT_HISTORY_URL.format(isin=target.isin, mic=mic),
        params={
            "format": "csv",
            "decimal_separator": ".",
            "date_form": "d/m/Y",
            "adjusted": "Y",
            "startdate": start.isoformat(),
            "enddate": end.isoformat(),
        },
        timeout=30,
    )
    resp.raise_for_status()
    dates, closes = parse_euronext_csv(resp.text)
    if not dates:
        return None
    market, currency = EURONEXT_MARKETS[mic]
    return {
        "dates": dates,
        "closes": closes,
        "currency": currency,
        "market": market,
        "provider": "euronext",
        "ref": {"provider": "euronext", "mic": mic},
    }


# ── Coinbase ───────────────────────────────────────────────────────────────────

def parse_coinbase(candles: list[list]) -> dict[str, float]:
    """date → close from Coinbase candles: [time, low, high, open, close, volume]."""
    out = {}
    for candle in candles:
        if len(candle) < 5 or candle[4] is None:
            continue
        out[datetime.fromtimestamp(candle[0], timezone.utc).date().isoformat()] = float(candle[4])
    return out


def fetch_coinbase(session: requests.Session, symbol: str, start: date, end: date) -> tuple[list[str], list[float]]:
    """Daily EUR closes, in windows of COINBASE_MAX_CANDLES days."""
    by_date: dict[str, float] = {}
    window_start = start
    while window_start <= end:
        window_end = min(end, window_start + timedelta(days=COINBASE_MAX_CANDLES - 1))
        resp = session.get(
            COINBASE_CANDLES_URL.format(pair=f"{symbol.upper()}-EUR"),
            params={
                "granularity": 86400,
                "start": window_start.isoformat(),
                "end": (window_end + timedelta(days=1)).isoformat(),
            },
            timeout=20,
        )
        resp.raise_for_status()
        by_date.update(parse_coinbase(resp.json()))
        window_start = window_end + timedelta(days=1)
    dates = sorted(by_date)
    return dates, [by_date[d] for d in dates]


# ── FX ─────────────────────────────────────────────────────────────────────────

def fetch_ecb_rates(currencies: set[str], start: date, end: date) -> dict[str, dict[str, float]]:
    """currency → {date: units per EUR}, from the ECB reference rates."""
    if not currencies:
        return {}
    resp = requests.get(
        ECB_URL.format(start=start.isoformat(), end=end.isoformat()),
        params={"base": "EUR", "symbols": ",".join(sorted(currencies))},
        timeout=30,
    )
    resp.raise_for_status()
    out: dict[str, dict[str, float]] = {c: {} for c in currencies}
    for day, rates in resp.json().get("rates", {}).items():
        for currency, rate in rates.items():
            out.setdefault(currency, {})[day] = float(rate)
    return out


def to_eur(
    dates: list[str], closes: list[float], currency: str | None, fx: dict[str, dict[str, float]]
) -> list[float] | None:
    """Closes converted to EUR at each day's ECB rate.

    A day without a fixing (ECB holidays, a US session on a TARGET holiday)
    takes the latest earlier rate; days before the first fixing take the first.
    None when the currency has no rates at all.
    """
    divisor = 1.0
    if currency in MINOR_UNITS:
        currency, divisor = MINOR_UNITS[currency], 100.0
    if not currency or currency == "EUR":
        return [round(c / divisor, 6) for c in closes]
    rates = fx.get(currency)
    if not rates:
        return None
    fix_dates = sorted(rates)
    out = []
    for day, close in zip(dates, closes):
        i = bisect_right(fix_dates, day) - 1
        rate = rates[fix_dates[max(i, 0)]]
        out.append(round(close / divisor / rate, 6))
    return out


# ── HTTP ───────────────────────────────────────────────────────────────────────

class HostBlocked(Exception):
    """A host answered 429: this run sends it no more requests."""

    def __init__(self, host: str, message: str):
        super().__init__(f"{host}: {message}")
        self.host = host


class PoliteSession(requests.Session):
    """A session that spaces out requests to each host, and stops sending a
    host anything after its first 429."""

    def __init__(self, min_interval: float = MIN_INTERVAL):
        super().__init__()
        self.headers.update(BROWSER_HEADERS)
        self.min_interval = min_interval
        self.blocked: set[str] = set()
        self._last: dict[str, float] = {}  # host → time.monotonic() of its last request

    def request(self, method, url, *args, **kwargs):
        host = urlsplit(str(url)).hostname or ""
        if host in self.blocked:
            raise HostBlocked(host, "not sent: already answered 429 in this run")
        last = self._last.get(host)
        if last is not None:
            wait = last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            resp = super().request(method, url, *args, **kwargs)
        finally:
            self._last[host] = time.monotonic()
        if resp.status_code == 429:
            self.blocked.add(host)
            raise HostBlocked(host, "429 Too Many Requests")
        return resp


# ── Export ─────────────────────────────────────────────────────────────────────

def fetch_series(session: requests.Session, target: Target, previous: dict | None, start: date, end: date) -> dict | None:
    """One holding's raw series: {dates, closes, currency, market, provider, ref?}."""
    if target.source == "coinbase":
        dates, closes = fetch_coinbase(session, target.symbol, start, end)
        return {"dates": dates, "closes": closes, "currency": "EUR", "market": "Coinbase", "provider": "coinbase"}

    # Which source and listing worked is carried over from the previous run
    # while the ISIN is the same, so a Euronext product skips the search.
    ref = (previous or {}).get("ref") or {}
    if (previous or {}).get("isin") != target.isin:
        ref = {}

    if target.exchange in US_EXCHANGES:
        fetchers = [lambda: fetch_nasdaq(session, target, start, end)]
    elif not target.isin:
        return None
    elif ref.get("provider") == "euronext" and ref.get("mic") in EURONEXT_MARKETS:
        fetchers = [lambda: fetch_euronext(session, target, start, end, ref["mic"])]
    else:
        fetchers = [
            lambda: fetch_justetf(session, target, start, end),
            lambda: fetch_euronext(session, target, start, end),
        ]

    # A source that fails or is blocked hands over to the next; the error only
    # surfaces when none of them priced the product.
    error: Exception | None = None
    for fetch in fetchers:
        try:
            series = fetch()
        except Exception as exc:
            error = exc
            continue
        if series and series["dates"]:
            return series
    if error is not None:
        raise error
    return None


def extend_back(
    old: dict | None, isin: str | None, start: str, dates: list[str], closes_eur: list[float]
) -> tuple[list[str], list[float]]:
    """Euronext serves two years at most: the previous run's older EUR closes
    for the same ISIN go in front, so the window keeps its full length."""
    if not old or old.get("isin") != isin or not dates:
        return dates, closes_eur
    head = [(d, c) for d, c in zip(old.get("dates") or [], old.get("closesEur") or []) if start <= d < dates[0]]
    return [d for d, _ in head] + dates, [c for _, c in head] + closes_eur


def build_series(
    session: PoliteSession, targets: list[Target], previous: dict
) -> tuple[dict, list[str]]:
    """symbol → series entry, plus the symbols nothing could be priced for."""
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=HISTORY_DAYS)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old_series = previous.get("series") or {}

    raw: dict[str, dict] = {}
    for target in targets:
        try:
            series = fetch_series(session, target, old_series.get(target.symbol), start, end)
        except HostBlocked as exc:
            print(f"  warning: {target.symbol}: {exc} — kept the previous copy.", file=sys.stderr)
            series = None
        except Exception as exc:
            print(f"  warning: {target.symbol}: request failed ({exc})", file=sys.stderr)
            series = None
        if series and series["dates"]:
            raw[target.symbol] = series

    foreign = {
        MINOR_UNITS.get(s["currency"], s["currency"])
        for s in raw.values()
        if s["currency"] and MINOR_UNITS.get(s["currency"], s["currency"]) != "EUR"
    }
    try:
        fx = fetch_ecb_rates(foreign, start, end)
    except Exception as exc:
        print(f"  warning: ECB rates request failed ({exc})", file=sys.stderr)
        fx = {}

    out: dict[str, dict] = {}
    unresolved: list[str] = []
    for target in targets:
        series = raw.get(target.symbol)
        closes_eur = to_eur(series["dates"], series["closes"], series["currency"], fx) if series else None
        if series and closes_eur:
            if series["provider"] == "euronext":
                series["dates"], closes_eur = extend_back(
                    old_series.get(target.symbol), target.isin, start.isoformat(), series["dates"], closes_eur
                )
            entry = {
                "source": series["provider"],
                "isin": target.isin,
                "market": series.get("market"),
                "currency": series["currency"],
                "at": now,
                "dates": series["dates"],
                "closesEur": closes_eur,
            }
            if series.get("ref"):
                entry["ref"] = series["ref"]
            out[target.symbol] = {k: v for k, v in entry.items() if v is not None}
        elif target.symbol in old_series:
            out[target.symbol] = old_series[target.symbol]
        else:
            unresolved.append(target.symbol)
    return dict(sorted(out.items())), unresolved


def splice(
    proxy_dates: list[str], proxy_closes: list[float], dates: list[str], closes: list[float]
) -> tuple[list[str], list[float]]:
    """One continuous series: the proxy until the target's first close, then the
    target's closes rescaled so its first one equals the proxy's that day (or
    the proxy's last before it). Returns carry over exactly; levels are the
    proxy's."""
    if not dates:
        return proxy_dates, proxy_closes
    start = dates[0]
    i = bisect_right(proxy_dates, start)
    if i == 0:
        return dates, closes
    scale = proxy_closes[i - 1] / closes[0]
    # Proxy closes strictly before the target's first date; from there on, the target.
    head = i - 1 if proxy_dates[i - 1] == start else i
    return proxy_dates[:head] + dates, proxy_closes[:head] + [round(c * scale, 4) for c in closes]


def build_benchmark(session: PoliteSession, previous: dict | None) -> dict | None:
    """The spliced benchmark series in EUR, or the previous run's on failure."""
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=HISTORY_DAYS)
    raw = {}
    for spec in (BENCHMARK, BENCHMARK_PROXY):
        target = Target(symbol=spec["symbol"], source="listed", isin=spec["isin"], exchange="XET", currency="EUR")
        try:
            series = fetch_series(session, target, None, start, end)
        except Exception as exc:
            print(f"  warning: benchmark {spec['symbol']}: request failed ({exc})", file=sys.stderr)
            series = None
        if not series or not series["dates"] or (series["currency"] or "EUR") != "EUR":
            return previous
        raw[spec["symbol"]] = series

    main, proxy = raw[BENCHMARK["symbol"]], raw[BENCHMARK_PROXY["symbol"]]
    dates, closes = splice(proxy["dates"], proxy["closes"], main["dates"], main["closes"])
    return {
        "symbol": BENCHMARK["symbol"],
        "name": BENCHMARK["name"],
        "isin": BENCHMARK["isin"],
        "proxy": {k: BENCHMARK_PROXY[k] for k in ("symbol", "name", "isin")},
        # First date that is the benchmark itself rather than the proxy.
        "splicedAt": main["dates"][0],
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": main["provider"],
        "dates": dates,
        "closesEur": closes,
    }


def is_fresh(previous: dict, targets: list[Target], max_age_hours: float) -> bool:
    """Is the last export recent enough, and does it still cover every holding?

    Same contract as marketcaps.is_fresh: a new holding forces a refresh
    however recent the file is, an unresolvable one doesn't keep forcing them.
    """
    series = previous.get("series") if isinstance(previous, dict) else None
    if not series or not previous.get("benchmark"):
        return False
    try:
        updated = datetime.fromisoformat(previous["updatedAt"])
    except (KeyError, TypeError, ValueError):
        return False
    if (datetime.now(timezone.utc) - updated).total_seconds() > max_age_hours * 3600:
        return False
    known = set(series) | set(previous.get("unresolved", []))
    return all(t.symbol in known for t in targets)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--output-dir",
        default=str(PROJECT_ROOT),
        help="Directory containing the data/ folder (default: the project root)",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        help=(
            "Do nothing if the existing export is younger than this and already "
            "covers every holding (how the web app's dev server runs it)."
        ),
    )
    args = parser.parse_args()

    out_dir = Path(args.output_dir).resolve() / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / OUT_NAME

    targets = collect_targets(out_dir)
    if not targets:
        raise SystemExit(
            f"No holdings found in {out_dir}/.\n"
            "  Run `plout degiro` / `plout revolut` first."
        )

    previous = _read_json(out_file) or {}
    if args.max_age_hours is not None and is_fresh(previous, targets, args.max_age_hours):
        print(f"Prices are up to date ({previous['updatedAt']}); nothing to fetch.")
        return

    print(f"Fetching daily prices for {len(targets)} holdings...", flush=True)
    session = PoliteSession()
    series, unresolved = build_series(session, targets, previous)
    benchmark = build_benchmark(session, previous.get("benchmark"))

    payload = {
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Nasdaq (US listings), justETF and Euronext (European listings), Coinbase (crypto), ECB reference rates (FX)",
        "baseCurrency": "EUR",
        "unresolved": unresolved,
        "series": series,
        "benchmark": benchmark,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False) + "\n")

    print(f"Wrote {len(series)} price series to {out_file}")
    if benchmark:
        print(f"  benchmark {benchmark['symbol']}: {benchmark['dates'][0]} → {benchmark['dates'][-1]}"
              f" ({benchmark['proxy']['symbol']} before {benchmark['splicedAt']})")
    else:
        print("  warning: no benchmark series — the return chart's index line is hidden.", file=sys.stderr)
    if unresolved:
        print(
            f"  warning: no prices for {', '.join(unresolved)} — they are left out "
            "of the correlation page.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
