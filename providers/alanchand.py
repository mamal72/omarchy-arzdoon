"""Read AlanChand's Persian currencies page, where rates are quoted in toman."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import override

from .base import (
    MAX_NAME_LENGTH,
    MAX_PRICE_ROWS,
    MAX_PRICE_VALUE,
    PriceRow,
    ProviderInfo,
    ProviderSnapshot,
    valid_code,
)
from .transport import fetch_page

INFO = ProviderInfo("alanchand", "AlanChand", "https://alanchand.com/currencies-price")

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
PRICE = re.compile(
    r"(?:[0-9]+|[0-9]{1,3}(?P<separator>[,٬ ])[0-9]{3}(?:(?P=separator)[0-9]{3})*)(?:\.[0-9]+)?"
)


def clean_text(value: str) -> str:
    return " ".join(value.split())


def numeric_value(value: str) -> int | float | None:
    text = clean_text(value).translate(DIGITS)
    if len(text) > 24 or PRICE.fullmatch(text) is None:
        return None
    text = text.replace(",", "").replace("٬", "").replace(" ", "")
    number = float(text) if "." in text else int(text)
    return number if 0 < number <= MAX_PRICE_VALUE else None


class CurrencyTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.table_depth = 0
        self.code = ""
        self.fields: dict[str, list[str]] = {}
        self.field = ""
        self.field_tag = ""
        self.in_small = False
        self.direction = "flat"
        self.rows: list[PriceRow] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        data = {key: value or "" for key, value in attrs}
        classes = set(data.get("class", "").split())
        live_key = "c." + self.code.lower()
        if tag == "table":
            if self.table_depth:
                self.table_depth += 1
            elif {"v4-ctbl", "v4-ltbl__t"} <= classes:
                self.table_depth = 1
            return
        if self.table_depth != 1 or len(self.rows) >= MAX_PRICE_ROWS:
            return

        if tag == "tr":
            prefix = INFO.url + "/"
            target = data.get("data-href", "")
            code = target.removeprefix(prefix).upper()
            self.code = code if target.startswith(prefix) and valid_code(code) else ""
            self.fields = {}
            self.field = self.field_tag = ""
            self.in_small = False
            self.direction = "flat"
        elif not self.code:
            return
        elif tag == "th" and data.get("scope") == "row":
            self.capture("name", tag)
        elif tag == "small" and self.field == "name":
            self.in_small = True
        elif data.get("data-live") == live_key and data.get("data-f") in {"s", "b"}:
            self.capture(data["data-f"], tag)
        elif "v4-pill" in classes and data.get("data-dir", live_key) == live_key:
            trend = {"v4-up", "v4-dn"} & classes
            if trend == {"v4-up"}:
                self.direction = "up"
            elif trend == {"v4-dn"}:
                self.direction = "down"

    def capture(self, field: str, tag: str) -> None:
        self.field = field
        self.field_tag = tag
        self.fields[field] = []

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "table" and self.table_depth:
            self.table_depth -= 1
            if not self.table_depth:
                self.code = ""
        elif self.table_depth == 1 and self.code:
            if tag == "tr":
                self.finish_row()
                self.code = ""
            elif tag == "small":
                self.in_small = False
            elif tag == self.field_tag:
                self.field = self.field_tag = ""

    @override
    def handle_data(self, data: str) -> None:
        if self.table_depth == 1 and self.code and self.field and not self.in_small:
            self.fields[self.field].append(data)

    def finish_row(self) -> None:
        name = clean_text("".join(self.fields.get("name", [])))
        sell = numeric_value("".join(self.fields.get("s", [])))
        buy = numeric_value("".join(self.fields.get("b", [])))
        if name and sell is not None and buy is not None:
            self.rows.append(
                {
                    "code": self.code,
                    "name": name[:MAX_NAME_LENGTH],
                    "buy": buy,
                    "sell": sell,
                    "direction": self.direction,
                }
            )


def parse(html: str) -> ProviderSnapshot:
    parser = CurrencyTableParser()
    parser.feed(html)
    parser.close()
    if not parser.rows:
        raise ValueError("no valid AlanChand currency quotes found")
    return {
        "schemaVersion": 1,
        "provider": {"id": INFO.id, "name": INFO.name, "url": INFO.url},
        "unit": "toman",
        "prices": parser.rows,
    }


def fetch(timeout: float = 12) -> ProviderSnapshot:
    return fetch_page(INFO.url, parse, timeout)
