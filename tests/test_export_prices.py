#!/usr/bin/env python3
"""Tests for the price exporter's offline parts: parsing, FX, symbol collection.

The correlation page trusts these series blindly — a close in the wrong
currency or on the wrong date shows up as a fake return spike, not an error.

    .venv/bin/python -m unittest discover -s tests -v
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from plout.exporters.prices import (
    HostBlocked,
    PoliteSession,
    Target,
    collect_targets,
    extend_back,
    fetch_series,
    is_fresh,
    parse_coinbase,
    parse_euronext_csv,
    parse_justetf,
    parse_nasdaq,
    pick_euronext_market,
    splice,
    to_eur,
)

JUSTETF = "https://www.justetf.com/api/etfs/IE0000000001/performance-chart"


class ParseTests(unittest.TestCase):
    def test_nasdaq_rows_become_ascending_closes(self):
        payload = {"data": {"tradesTable": {"rows": [
            {"date": "01/03/2024", "close": "$1,011.50"},
            {"date": "01/02/2024", "close": "$10.00"},
            {"date": "bad", "close": "$12.00"},
            {"date": "01/04/2024", "close": "N/A"},
        ]}}}
        self.assertEqual(parse_nasdaq(payload), (["2024-01-02", "2024-01-03"], [10.0, 1011.5]))

    def test_nasdaq_unknown_symbol_is_empty(self):
        self.assertEqual(parse_nasdaq({"data": None}), ([], []))

    def test_justetf_drops_carried_forward_weekends(self):
        payload = {"series": [
            {"date": "2024-01-05", "value": {"raw": 10.0}},  # Friday
            {"date": "2024-01-06", "value": {"raw": 10.0}},  # Saturday
            {"date": "2024-01-07", "value": {"raw": 10.0}},  # Sunday
            {"date": "2024-01-08", "value": {"raw": 11.0}},
            {"date": "2024-01-09", "value": None},
        ]}
        self.assertEqual(parse_justetf(payload), (["2024-01-05", "2024-01-08"], [10.0, 11.0]))

    def test_euronext_csv_reads_the_close_column(self):
        text = (
            '\ufeff"Historical Data"\n"From 2024-01-01 to 2024-01-05"\nNL0000000001\n'
            'Date;Open;High;Low;Last;Close;"Number of Shares"\n'
            "03/01/2024;1;1;1;1;11.5;10\n02/01/2024;1;1;1;1;10.25;10\n"
        )
        self.assertEqual(parse_euronext_csv(text), (["2024-01-02", "2024-01-03"], [10.25, 11.5]))

    def test_euronext_prefers_degiros_own_venue(self):
        results = [
            {"isin": "NL1", "mic": "DPAR"},
            {"isin": "NL1", "mic": "XAMS"},
            {"isin": "NL1", "mic": "XPAR"},
            {"isin": "", "mic": ""},
        ]
        self.assertEqual(pick_euronext_market(results, "NL1", "EPA"), "XPAR")
        self.assertEqual(pick_euronext_market(results, "NL1", "TDG"), "XAMS")
        self.assertIsNone(pick_euronext_market(results, "NL2", "EPA"))

    def test_coinbase_candle_close_is_index_4(self):
        midnight = int(datetime(2024, 1, 2, tzinfo=timezone.utc).timestamp())
        self.assertEqual(
            parse_coinbase([[midnight, 1.0, 3.0, 2.0, 2.5, 100.0]]), {"2024-01-02": 2.5}
        )


class FxTests(unittest.TestCase):
    FX = {"USD": {"2024-01-02": 1.10, "2024-01-04": 1.25}, "GBP": {"2024-01-02": 0.5}}

    def test_eur_is_untouched(self):
        self.assertEqual(to_eur(["2024-01-02"], [10.0], "EUR", {}), [10.0])

    def test_divides_by_units_per_eur_and_forward_fills(self):
        dates = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
        out = to_eur(dates, [11.0, 11.0, 11.0, 12.5], "USD", self.FX)
        # 01-01 predates the first fixing, 01-03 has none: both borrow a neighbour.
        self.assertEqual(out, [10.0, 10.0, 10.0, 10.0])

    def test_pence_are_divided_by_100(self):
        self.assertEqual(to_eur(["2024-01-02"], [250.0], "GBX", self.FX), [5.0])

    def test_unknown_currency_is_none(self):
        self.assertIsNone(to_eur(["2024-01-02"], [1.0], "JPY", self.FX))


class ExtendBackTests(unittest.TestCase):
    OLD = {"isin": "NL1", "dates": ["2023-01-02", "2024-01-02", "2024-06-03"], "closesEur": [1.0, 2.0, 3.0]}

    def test_older_closes_go_in_front_of_the_window(self):
        dates, closes = extend_back(self.OLD, "NL1", "2023-06-01", ["2024-06-03", "2024-06-04"], [3.5, 4.0])
        self.assertEqual(dates, ["2024-01-02", "2024-06-03", "2024-06-04"])
        self.assertEqual(closes, [2.0, 3.5, 4.0])

    def test_other_isin_is_ignored(self):
        self.assertEqual(extend_back(self.OLD, "NL2", "2023-01-01", ["2024-06-03"], [3.5]), (["2024-06-03"], [3.5]))


class CollectTests(unittest.TestCase):
    def test_collects_etfs_skips_currencies_and_backfills_isin(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "positions.json").write_text(json.dumps({"positions": [
                {"id": "1", "symbol": "AAA", "productType": "STOCK", "exchange": "nsy",
                 "currency": "USD", "isin": "US0000000001"},
                {"id": "2", "symbol": "EEE", "productType": "ETF", "exchange": "TDG",
                 "currency": "EUR"},
                {"id": "3", "symbol": "CCC", "productType": "CURRENCY"},
            ]}))
            (out / "taxes.json").write_text(json.dumps({"trades": [
                {"productId": "2", "isin": "IE0000000002"},
            ]}))
            (out / "revolut.json").write_text(json.dumps({"positions": [{"symbol": "BTC"}]}))

            targets = {t.symbol: t for t in collect_targets(out)}

        self.assertEqual(set(targets), {"AAA", "EEE", "BTC"})
        self.assertEqual(targets["AAA"].isin, "US0000000001")
        self.assertEqual(targets["AAA"].exchange, "NSY")
        self.assertEqual(targets["EEE"].isin, "IE0000000002")
        self.assertEqual(targets["BTC"].source, "coinbase")


class FreshTests(unittest.TestCase):
    def previous(self, hours_ago: float, symbols, unresolved=()):
        updated = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        return {
            "updatedAt": updated.isoformat(),
            "series": {s: {} for s in symbols},
            "unresolved": list(unresolved),
            "benchmark": {"dates": []},
        }

    def targets(self, *symbols):
        return [Target(symbol=s, source="listed") for s in symbols]

    def test_recent_and_complete_is_fresh(self):
        self.assertTrue(is_fresh(self.previous(1, ["A"], ["B"]), self.targets("A", "B"), 12))

    def test_stale_file_is_not_fresh(self):
        self.assertFalse(is_fresh(self.previous(13, ["A"]), self.targets("A"), 12))

    def test_new_holding_forces_refresh(self):
        self.assertFalse(is_fresh(self.previous(1, ["A"]), self.targets("A", "B"), 12))

    def test_missing_benchmark_forces_refresh(self):
        previous = self.previous(1, ["A"])
        del previous["benchmark"]
        self.assertFalse(is_fresh(previous, self.targets("A"), 12))


class SpliceTests(unittest.TestCase):
    def test_target_continues_proxy_returns(self):
        dates, closes = splice(
            ["2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21"], [100.0, 102.0, 104.0, 999.0],
            ["2026-08-20", "2026-08-21"], [4.0, 4.4],
        )
        self.assertEqual(dates, ["2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21"])
        # From the 20th it's the target rescaled to the proxy's level: +10 %.
        self.assertEqual(closes, [100.0, 102.0, 104.0, 114.4])

    def test_target_listing_on_a_proxy_holiday(self):
        dates, closes = splice(["2026-08-18", "2026-08-19"], [100.0, 102.0], ["2026-08-20"], [4.0])
        self.assertEqual(dates, ["2026-08-18", "2026-08-19", "2026-08-20"])
        self.assertEqual(closes, [100.0, 102.0, 102.0])


def fake_response(status: int) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    return resp


class PoliteSessionTest(unittest.TestCase):
    """A rate-limited host must not keep getting hammered: one 429 ends the run's requests to it."""

    def test_stops_sending_to_a_host_after_a_429(self):
        session = PoliteSession(min_interval=0)
        with mock.patch.object(requests.Session, "request", return_value=fake_response(429)) as sent:
            with self.assertRaises(HostBlocked):
                session.get(f"{JUSTETF}?a")
            with self.assertRaises(HostBlocked):
                session.get(f"{JUSTETF}?b")
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(session.blocked, {"www.justetf.com"})

    def test_other_hosts_still_go_through_once_one_is_blocked(self):
        session = PoliteSession(min_interval=0)
        session.blocked.add("www.justetf.com")
        with mock.patch.object(requests.Session, "request", return_value=fake_response(200)) as sent:
            session.get("https://api.exchange.coinbase.com/products/BTC-EUR/candles")
        self.assertEqual(sent.call_count, 1)

    def test_spaces_out_requests_to_the_same_host(self):
        session = PoliteSession(min_interval=1.0)
        with mock.patch.object(requests.Session, "request", return_value=fake_response(200)), \
                mock.patch("plout.exporters.prices.time.sleep") as slept:
            session.get("https://api.nasdaq.com/a")
            session.get("https://www.justetf.com/b")
            session.get("https://api.nasdaq.com/c")
        slept.assert_called_once()
        self.assertGreater(slept.call_args.args[0], 0.9)


class RoutingTests(unittest.TestCase):
    SERIES = {"dates": ["2024-01-02"], "closes": [1.0], "currency": "EUR", "market": "x", "provider": "x"}

    def route(self, target, previous=None, **fetchers):
        calls = []

        def fake(name):
            def fetch(*args, **kwargs):
                calls.append(name)
                result = fetchers.get(name)
                if isinstance(result, Exception):
                    raise result
                return result
            return fetch

        with mock.patch("plout.exporters.prices.fetch_nasdaq", fake("nasdaq")), \
                mock.patch("plout.exporters.prices.fetch_justetf", fake("justetf")), \
                mock.patch("plout.exporters.prices.fetch_euronext", fake("euronext")):
            result = fetch_series(None, target, previous, None, None)
        return result, calls

    def test_us_listing_goes_to_nasdaq(self):
        target = Target("AAA", "listed", isin="US1", exchange="NSY")
        self.assertEqual(self.route(target, nasdaq=self.SERIES), (self.SERIES, ["nasdaq"]))

    def test_european_listing_falls_back_to_euronext(self):
        target = Target("BBB", "listed", isin="NL1", exchange="EPA")
        result, calls = self.route(target, justetf=None, euronext=self.SERIES)
        self.assertEqual(calls, ["justetf", "euronext"])

    def test_blocked_source_hands_over_and_only_raises_when_all_fail(self):
        target = Target("BBB", "listed", isin="NL1", exchange="EPA")
        blocked = HostBlocked("www.justetf.com", "429")
        self.assertEqual(self.route(target, justetf=blocked, euronext=self.SERIES)[0], self.SERIES)
        with self.assertRaises(HostBlocked):
            self.route(target, justetf=blocked, euronext=None)

    def test_cached_euronext_market_skips_justetf(self):
        target = Target("BBB", "listed", isin="NL1", exchange="EPA")
        previous = {"isin": "NL1", "ref": {"provider": "euronext", "mic": "XPAR"}}
        self.assertEqual(self.route(target, previous, euronext=self.SERIES)[1], ["euronext"])


if __name__ == "__main__":
    unittest.main()
