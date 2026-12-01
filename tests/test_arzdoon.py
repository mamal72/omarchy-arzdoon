from __future__ import annotations

import contextlib
import io
import json
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import build_opener
from urllib.response import addinfourl

from currency_policy import CANONICAL_ORDER, normalize_prices
from providers import PROVIDERS
from providers.alanchand import numeric_value, parse
from providers.base import (
    MAX_PRICE_ROWS,
    MAX_RESPONSE_BYTES,
    PriceRow,
    ProviderInfo,
    ProviderSnapshot,
)
from providers.transport import RejectRedirects, fetch_page, read_page

ROOT = Path(__file__).resolve().parent.parent


def price_row(code: str, name: str) -> PriceRow:
    return {
        "code": code,
        "name": name,
        "buy": None,
        "sell": None,
        "direction": "flat",
    }


class AlanChandProviderTests(unittest.TestCase):
    def test_parses_currency_tables_and_preserves_quote_basis(self) -> None:
        html = (ROOT / "tests/fixtures/alanchand.html").read_text(encoding="utf-8")
        result = parse(html)
        rows = result["prices"]

        self.assertEqual(
            [row["code"] for row in rows], ["EUR", "JPY", "AMD", "USD", "USD-IST", "USD-HAV"]
        )
        self.assertEqual(
            [(row["sell"], row["buy"], row["direction"]) for row in rows[:4]],
            [
                (322000, 318800, "up"),
                (185000, 181300, "down"),
                (82280.5, 80640, "flat"),
                (296250, 293300, "down"),
            ],
        )
        self.assertEqual(rows[1]["name"], "صد ین ژاپن")
        self.assertEqual(rows[2]["name"], "صد درام ارمنستان")
        self.assertEqual(result["unit"], "toman")
        self.assertEqual(
            [row["code"] for row in normalize_prices(rows)],
            ["USD", "EUR", "AMD", "JPY", "USD-HAV"],
        )

    def test_caps_rows_and_rejects_invalid_codes(self) -> None:
        def row(code: str) -> str:
            return (
                f'<tr data-href="https://alanchand.com/currencies-price/{code}">'
                '<th scope="row">Test</th>'
                f'<td data-live="c.{code.lower()}" data-f="s">2</td>'
                f'<td data-live="c.{code.lower()}" data-f="b">1</td></tr>'
            )

        rows = "".join(row(f"C{index}") for index in range(MAX_PRICE_ROWS + 50))
        result = parse(
            f'<table class="v4-ctbl v4-ltbl__t">{row("long-invalid-code")}{rows}</table>'
        )
        self.assertEqual(
            [price["code"] for price in result["prices"]],
            [f"C{index}" for index in range(MAX_PRICE_ROWS)],
        )

    def test_rejects_legacy_markup_and_empty_tables(self) -> None:
        for html in ('<table class="CurrencyTbl"></table>', '<table class="v4-ctbl v4-ltbl__t">'):
            with self.subTest(html=html), self.assertRaisesRegex(ValueError, "no valid"):
                parse(html)

    def test_rejects_invalid_prices(self) -> None:
        for value in ("", "-", "nan", "1e999", "0", "-1", "9" * 30, "1,23", "12%", "1_000"):
            with self.subTest(value=value):
                self.assertIsNone(numeric_value(value))
        self.assertEqual(numeric_value("1,234"), 1234)


class CurrencyPolicyTests(unittest.TestCase):
    def test_canonical_order_matches_the_product_order(self) -> None:
        rows = [price_row(code, code) for code in reversed(CANONICAL_ORDER)]

        normalized = normalize_prices(rows)

        self.assertEqual([row["code"] for row in normalized], list(CANONICAL_ORDER))

    def test_filters_istanbul_dollar_and_applies_shared_order(self) -> None:
        rows = [
            price_row("ZZZ", "Unknown first"),
            price_row("AED", "درهم"),
            price_row("USD-IST", "دلار استانبول"),
            price_row("USD", "دلار آمریکا"),
            price_row("EUR", "یورو"),
            price_row("YYY", "Unknown second"),
        ]

        normalized = normalize_prices(rows)

        self.assertEqual(
            [row["code"] for row in normalized],
            ["USD", "EUR", "AED", "ZZZ", "YYY"],
        )


class RedirectResponse(addinfourl):
    msg = "Found"


class TransportTests(unittest.TestCase):
    def test_redirect_closes_without_reading_or_following(self) -> None:
        opener = build_opener(RejectRedirects())
        headers = Message()
        headers["Location"] = "https://alanchand.com/other"
        body = io.BytesIO(b"redirect")
        response = RedirectResponse(body, headers, "https://alanchand.com/currencies-price", 302)
        with (
            patch.object(opener, "_open", return_value=response) as request,
            patch("providers.transport.build_opener", return_value=opener),
            patch.object(response, "read", wraps=body.read) as read,
            self.assertRaises(HTTPError),
        ):
            read_page("https://alanchand.com/currencies-price", time.monotonic() + 1)
        request.assert_called_once()
        read.assert_not_called()
        self.assertTrue(body.closed)

    def test_response_body_cap(self) -> None:
        for extra in (0, 1):
            with self.subTest(extra=extra):
                response = addinfourl(
                    io.BytesIO(b"a" * (MAX_RESPONSE_BYTES + extra)),
                    Message(),
                    "https://example.org",
                )
                opener = build_opener()
                with (
                    patch.object(opener, "open", return_value=response),
                    patch("providers.transport.build_opener", return_value=opener),
                ):
                    if extra:
                        with self.assertRaisesRegex(ValueError, "too large"):
                            read_page("https://example.org", time.monotonic() + 1)
                    else:
                        self.assertEqual(
                            len(read_page("https://example.org", time.monotonic() + 1)),
                            MAX_RESPONSE_BYTES,
                        )

    def test_refresh_deadline_includes_fetch(self) -> None:
        started = Event()
        release = Event()

        def stalled_page(url: str, deadline: float) -> str:
            started.set()
            release.wait(5)
            return ""

        try:
            with (
                patch("providers.transport.read_page", side_effect=stalled_page),
                self.assertRaisesRegex(TimeoutError, "timed out"),
            ):
                fetch_page("https://example.org", parse, 0.1)
            self.assertTrue(started.is_set())
            self.assertFalse(release.is_set())
        finally:
            release.set()


@dataclass
class FixtureProvider:
    INFO: ProviderInfo
    sell: int
    offline: bool = False

    def fetch(self, timeout: float) -> ProviderSnapshot:
        if self.offline:
            raise OSError("provider unavailable")
        return {
            "schemaVersion": 1,
            "provider": {"id": self.INFO.id, "name": self.INFO.name, "url": self.INFO.url},
            "unit": "toman",
            "prices": [{**price_row("USD", "Dollar"), "sell": self.sell, "buy": self.sell - 1}],
        }


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.root = self.directory / "cache" / "arzdoon"
        self.first = FixtureProvider(
            ProviderInfo("alanchand", "AlanChand", "https://example.org"), 10
        )
        self.second = FixtureProvider(ProviderInfo("fixture", "Fixture", "https://example.com"), 20)
        env = patch.dict("os.environ", {"XDG_CACHE_HOME": str(self.root.parent)})
        registry = patch.dict(PROVIDERS, {"alanchand": self.first, "fixture": self.second})
        self.addCleanup(env.stop)
        self.addCleanup(registry.stop)
        env.start()
        registry.start()
        self.cli = runpy.run_path(str(ROOT / "bin/arzdoon"))["main"]

    def invoke(self, *args: str, success: bool = True) -> dict[str, object]:
        state = self.directory / "state.json"
        argv = ["arzdoon", "--state-file", str(state), *args]
        with (
            patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(self.cli(), 0 if success else 1, stderr.getvalue())
        return cast(dict[str, object], json.loads((stdout if success else stderr).getvalue()))

    def test_scoped_cache_and_pins_survive_provider_switches(self) -> None:
        self.first.offline = True
        self.assertIn("provider unavailable", str(self.invoke("snapshot", success=False)["error"]))
        self.assertEqual(len(cast(list[object], self.invoke("providers")["providers"])), 2)
        self.first.offline = False
        for provider, pin in ((self.first, "EUR"), (self.second, "JPY")):
            with self.subTest(provider=provider.INFO.id):
                self.invoke("set-provider", provider.INFO.id)
                self.invoke("pin", pin)
                result = self.invoke("snapshot")
                self.assertFalse(result["stale"])
                self.assertEqual(result["pins"], [pin])
                self.assertTrue((self.root / f"{provider.INFO.id}.json").exists())

        self.first.offline = self.second.offline = True
        for provider, pin in ((self.first, "EUR"), (self.second, "JPY")):
            with self.subTest(provider=provider.INFO.id):
                result = self.invoke("snapshot", "--provider", provider.INFO.id)
                self.assertTrue(result["stale"])
                self.assertEqual(
                    result["provider"],
                    {"id": provider.INFO.id, "name": provider.INFO.name, "url": provider.INFO.url},
                )
                self.assertEqual(result["selectedProvider"], provider.INFO.id)
                self.assertEqual(result["pins"], [pin])
                self.assertEqual(cast(list[PriceRow], result["prices"])[0]["sell"], provider.sell)

    def test_filtered_empty_snapshot_preserves_last_good_prices(self) -> None:
        previous = self.invoke("snapshot")
        excluded = self.first.fetch(1)
        excluded["prices"][0]["code"] = "USD-IST"
        with patch.object(self.first, "fetch", return_value=excluded):
            stale = self.invoke("snapshot")
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["prices"], previous["prices"])

    def test_legacy_cache_matches_provider_and_explicit_cache_is_isolated(self) -> None:
        legacy = self.root / "snapshot.json"
        self.invoke("--cache-file", str(legacy), "snapshot", "--provider", "alanchand")
        self.first.offline = self.second.offline = True
        self.assertTrue(self.invoke("snapshot", "--provider", "alanchand")["stale"])
        self.assertTrue(
            self.invoke("--cache-file", str(legacy), "snapshot", "--provider", "alanchand")["stale"]
        )
        self.assertIn(
            "fixture:", str(self.invoke("snapshot", "--provider", "fixture", success=False))
        )
        self.assertIn(
            "alanchand:",
            str(
                self.invoke(
                    "--cache-file",
                    str(self.directory / "new.json"),
                    "snapshot",
                    "--provider",
                    "alanchand",
                    success=False,
                )
            ),
        )


class StateTests(unittest.TestCase):
    def run_cli(self, state: Path, *args: str) -> dict[str, object]:
        completed = subprocess.run(
            [str(ROOT / "bin/arzdoon"), "--state-file", str(state), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        result: object = json.loads(completed.stdout)
        if not isinstance(result, dict):
            self.fail("CLI response must be a JSON object")
        return cast(dict[str, object], result)

    def test_pins_toggle_per_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            pinned = self.run_cli(state, "pin", "eur", "--provider", "alanchand")
            removed = self.run_cli(state, "pin", "EUR", "--provider", "alanchand")

            self.assertEqual(pinned["pins"], ["EUR"])
            self.assertEqual(pinned["selectedProvider"], "alanchand")
            self.assertEqual(removed["pins"], [])
            self.assertNotIn("favorites", removed)

    def test_rejects_invalid_pin_codes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            completed = subprocess.run(
                [str(ROOT / "bin/arzdoon"), "--state-file", str(state), "pin", "bad;code"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertFalse(state.exists())


if __name__ == "__main__":
    unittest.main()
