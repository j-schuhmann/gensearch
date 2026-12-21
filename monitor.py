#!/usr/bin/env python3
"""Poll public Austrian housing listings and notify matching new offers."""

from __future__ import annotations

import argparse
import calendar
import errno
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import (
    HTTPCookieProcessor,
    Request,
    build_opener,
    urlopen,
)


USER_AGENT = (
    "Mozilla/5.0 (compatible; OesterreichGBVMonitor/1.0; "
    "+https://github.com/) Python-urllib"
)
REQUEST_TIMEOUT_SECONDS = 5
BWSG_REQUEST_TIMEOUT_SECONDS = 20
MIN_REQUEST_INTERVAL_SECONDS = 1.5
MAX_SOZIALBAU_PAGES = 2
MAX_LEBENSWERT_PAGES = 20
MAX_STATE_AGE_DAYS = 180
MAX_STATE_ENTRIES = 10_000
STATE_INITIALIZED_KEY = "__initialized__"
MIN_TELEGRAM_CHAT_INTERVAL_SECONDS = 1.0
TELEGRAM_MAX_ATTEMPTS = 3
TELEGRAM_RETRY_BACKOFF_SECONDS = 1.0


class TelegramConnectionError(RuntimeError):
    pass


class SourceTimeoutError(RuntimeError):
    pass


OFFER_LINKS = {
    "gesiba": re.compile(r"/immobilien/wohnungen/[^/?#]+", re.IGNORECASE),
    "heimbau": re.compile(r"/wohnung/[^/?#]+", re.IGNORECASE),
    "bauhilfe": re.compile(r"/archive/wohnungen/[^/?#]+", re.IGNORECASE),
    "bwsg": re.compile(r"/objekt/[^/?#]+", re.IGNORECASE),
    "wiensued": re.compile(r"/object/[^/?#]+", re.IGNORECASE),
    "oesw": re.compile(
        r"/immobilienangebot/projektdetail/[^?#]+|/das-lee/?$",
        re.IGNORECASE,
    ),
    "oevw": re.compile(r"/suche/\d+-[^/?#]+", re.IGNORECASE),
    "wohnenat": re.compile(
        r"/immobilienangebot/genossenschaftswohnung/[^/?#]+",
        re.IGNORECASE,
    ),
    "lebenswert": re.compile(r"/objekt/\d+", re.IGNORECASE),
    "siedlungsunion": re.compile(r"/wohnen/sofort/[^/?#]+", re.IGNORECASE),
    "arwag": re.compile(r"/immobilien/[^/?#]+", re.IGNORECASE),
}
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "header", "li", "main", "ol", "p", "section", "table", "td",
    "th", "tr", "ul",
}
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
COMMERCIAL_TERMS = (
    "geschäftslokal", "büro", "café", "stellplatz", "gewerbeobjekt",
)


@dataclass(frozen=True)
class Offer:
    source: str
    title: str
    url: str
    location: str | None
    area_m2: float | None
    rooms: float | None
    monthly_cost: float | None
    purchase_price: float | None
    offer_id: str
    searchable_text: str
    rooms_max: float | None = None
    project_units: int | None = None
    ignore_monthly_cost_filter: bool = False


class _Node:
    def __init__(
        self,
        tag: str,
        attrs: dict[str, str | None] | None = None,
        parent: _Node | None = None,
    ) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.parent = parent
        self.children: list[_Node | str] = []

    def text(self) -> str:
        parts: list[str] = []
        for child in self.children:
            parts.append(child.text() if isinstance(child, _Node) else child)
        separator = "\n" if self.tag in BLOCK_TAGS else " "
        return separator.join(parts)

    def descendants(self) -> list[_Node]:
        nodes = [self]
        for child in self.children:
            if isinstance(child, _Node):
                nodes.extend(child.descendants())
        return nodes


class _DocumentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self.stack = [self.root]

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        node = _Node(tag.lower(), dict(attrs), self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if any(node.tag in {"script", "style", "noscript"} for node in self.stack):
            return
        if data.strip():
            self.stack[-1].children.append(data.strip())


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _parse_number(value: str) -> float | None:
    value = value.strip().replace(" ", "")
    if not value:
        return None
    if "," in value:
        value = value.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", value):
        value = value.replace(".", "")
    try:
        return float(value)
    except ValueError:
        return None


def _first_number(patterns: tuple[str, ...], text: str) -> float | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = _parse_number(match.group(1))
            if value is not None:
                return value
    return None


def _extract_area(text: str) -> float | None:
    return _first_number(
        (
            r"(\d[\d.,]*)\s*m\s*(?:²|2)(?!\w)",
            r"(\d[\d.,]*)\s*(?:m²|m2|qm)(?!\w)",
            r"(?:m²|m2|qm)\s*(\d[\d.,]*)",
        ),
        text,
    )


def _extract_rooms(text: str) -> float | None:
    for pattern in (
        r"\bZimmer\s*[:=]?\s*(\d[\d.,]*)\s*[-–]\s*\d[\d.,]*",
        r"(\d[\d.,]*)\s*[-–]\s*\d[\d.,]*\s+Zimmer\b",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            rooms = _parse_number(match.group(1))
            if rooms is not None and 0 < rooms <= 20:
                return rooms
    for pattern in (
        r"\bZimmer\s*[:=]?\s*(\d[\d.,]*)",
        r"(\d[\d.,]*)\s*(?:[-–]\s*)?Zimmer\b",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            rooms = _parse_number(match.group(1))
            if rooms is not None and 0 < rooms <= 20:
                return rooms
    return None


def _extract_oevw_rooms(text: str) -> float | None:
    match = re.search(r"(\d[\d.,]*)\s+Zimmer\b", text, re.IGNORECASE)
    if not match:
        return None
    rooms = _parse_number(match.group(1))
    return rooms if rooms is not None and 0 < rooms <= 20 else None


def _extract_rooms_max(text: str) -> float | None:
    for pattern in (
        r"\bZimmer\s*[:=]?\s*\d[\d.,]*\s*[-–]\s*(\d[\d.,]*)",
        r"\d[\d.,]*\s*[-–]\s*(\d[\d.,]*)\s+Zimmer\b",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            rooms = _parse_number(match.group(1))
            if rooms is not None and 0 < rooms <= 20:
                return rooms
    return None


def _extract_cost(text: str) -> float | None:
    amount = (
        r"(?:\d{1,3}(?:[.\s]\d{3})+(?:,\d{1,2})?"
        r"|\d+(?:[.,]\d{1,2})?)"
    )
    return _first_number(
        (
            rf"€\s*({amount})(?![\d.,])",
            rf"({amount})\s*€",
        ),
        text,
    )


def _extract_location(text: str) -> str | None:
    match = re.search(
        r"\b(\d{4})\s+((?:St\.|Bad|Wiener)\s+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]*|"
        r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.'-]*)",
        text,
    )
    return f"{match.group(1)} {match.group(2)}" if match else None


def _extract_siedlungsunion_location(text: str) -> str | None:
    location = _extract_location(text)
    if location:
        return location
    match = re.search(r"\b(\d{1,2})\s*\.,", text)
    if not match:
        return None
    district = int(match.group(1))
    if not 1 <= district <= 23:
        return None
    return f"{1000 + district * 10:04d} Wien"


def _card_text(anchor: _Node) -> str:
    current: _Node | None = anchor
    best = _clean_text(anchor.text())
    for _ in range(8):
        if current is None:
            break
        text = _clean_text(current.text())
        if text and len(text) <= 1800:
            best = text
            signals = sum(
                marker in text.casefold()
                for marker in ("m²", "m2", "zimmer", "€", "fläche", "status")
            )
            if signals >= 2:
                return text
            classes = str(current.attrs.get("class") or "").casefold()
            if signals and any(
                marker in classes
                for marker in ("card", "object", "listing", "wohnung", "immobil")
            ):
                return text
        current = current.parent
    return best


def _extract_siedlungsunion_cost(anchor: _Node) -> float | None:
    current: _Node | None = anchor
    for _ in range(10):
        if current is None:
            break
        classes = str(current.attrs.get("class") or "").split()
        if current.tag == "div" and "settlers-estate" in classes:
            amounts: list[float] = []
            for node in current.descendants():
                classes = str(node.attrs.get("class") or "").split()
                has_euro_icon = any(
                    child.tag == "i"
                    and "uk-icon-euro" in str(child.attrs.get("class") or "").split()
                    for child in node.descendants()
                )
                if node.tag != "div" or "uk-text-bold" not in classes or not has_euro_icon:
                    continue
                amount = _first_number((r"(\d[\d.,]*)",), _clean_text(node.text()))
                if amount is not None:
                    amounts.append(amount)
            return amounts[0] if len(amounts) == 1 else None
        current = current.parent
    return None


def _offer_card_text(anchor: _Node, source_id: str) -> str:
    anchor_text = _clean_text(anchor.text())
    if source_id == "siedlungsunion":
        current: _Node | None = anchor
        for _ in range(10):
            if current is None:
                break
            classes = str(current.attrs.get("class") or "").split()
            if current.tag == "div" and "settlers-estate" in classes:
                return _clean_text(current.text())
            current = current.parent
        return anchor_text
    if source_id in {"gesiba", "oesw"} and anchor_text:
        return anchor_text
    if source_id == "bwsg" and any(
        marker in anchor_text.casefold()
        for marker in ("m²", "m2", "zimmer", "€")
    ):
        return anchor_text
    return _card_text(anchor)


def _title(anchor: _Node, card_text: str) -> str:
    title = _clean_text(anchor.text() or str(anchor.attrs.get("title") or ""))
    if not title:
        title = card_text
    title = re.split(
        r"\s+(?:\d[\d.,]*\s*(?:m²|m2|qm)|\d[\d.,]*\s*Zimmer|"
        r"\d{4}\s+[A-ZÄÖÜ]|Postleitzahl\s*:|Anzahl der Zimmer\s*:|"
        r"Wohnnutzfläche\s*:|monatl\.?\s+Entgelt\s*:|Bezugsdatum\s*:|"
        r"Kaution\s*:|Wohnverhältnis|Status|Fläche in m²|Wohneinheiten|"
        r"Fertigstellung)",
        title,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return title[:160].strip() or "Wohnungsangebot"


def _should_include(source_id: str, text: str, monthly_cost: float | None) -> bool:
    folded = text.casefold()
    if source_id == "lebenswert":
        if not re.search(
            r"\b(?:miete|mietpreis|mietzins|monatliche\s+(?:kosten|belastung))\b",
            folded,
        ):
            return False
    if source_id == "wiensued" and "sofort verfügbar" not in folded:
        return False
    if source_id == "gesiba":
        available = any(
            marker in folded
            for marker in ("sofort verfügbar", "besichtigung möglich", "bezugsfertig")
        )
        if not available and monthly_cost is None:
            return False
    if source_id == "bwsg" and any(term in folded for term in COMMERCIAL_TERMS):
        return False
    return True


def _parse_bauhilfe_offers(
    source: dict[str, Any],
    page_url: str,
    page: str,
) -> list[Offer]:
    parser = _DocumentParser()
    parser.feed(page)
    offers: list[Offer] = []
    seen_urls: set[str] = set()
    for article in parser.root.descendants():
        classes = str(article.attrs.get("class") or "").split()
        if article.tag != "article" or "elementor-post" not in classes:
            continue
        card = _clean_text(article.text())
        anchor = next(
            (
                node
                for node in article.descendants()
                if node.tag == "a"
                and node.attrs.get("href")
                and OFFER_LINKS["bauhilfe"].search(
                    urlparse(urljoin(page_url, str(node.attrs["href"]))).path
                )
                and _clean_text(node.text())
            ),
            None,
        )
        if anchor is None:
            anchor = next(
                (
                    node
                    for node in article.descendants()
                    if node.tag == "a"
                    and node.attrs.get("href")
                    and OFFER_LINKS["bauhilfe"].search(
                        urlparse(urljoin(page_url, str(node.attrs["href"]))).path
                    )
                ),
                None,
            )
        if anchor is None:
            continue

        offer_url = urljoin(page_url, str(anchor.attrs["href"]))
        if offer_url in seen_urls:
            continue
        seen_urls.add(offer_url)
        title = _clean_text(anchor.text()) or _title(anchor, card)
        identity = hashlib.sha256(
            f"{source['id']}|{offer_url}".encode("utf-8")
        ).hexdigest()
        offers.append(
            Offer(
                source=source["name"],
                title=title,
                url=offer_url,
                location=_extract_location(card),
                area_m2=None,
                rooms=_extract_rooms(card),
                monthly_cost=None,
                purchase_price=None,
                offer_id=identity,
                searchable_text=card,
            )
        )
    return offers


def _parse_sgn_offers(
    source: dict[str, Any],
    page_url: str,
    page: str,
) -> list[Offer]:
    parser = _DocumentParser()
    parser.feed(page)
    offers: list[Offer] = []
    seen_urls: set[str] = set()
    for anchor in parser.root.descendants():
        href = anchor.attrs.get("href") if anchor.tag == "a" else None
        if not href or not re.search(r"suche/wohnung/id/\d+\.html$", href, re.I):
            continue

        row = anchor.parent.parent if anchor.parent is not None else None
        if row is None or row.tag != "tr":
            continue
        cells = [
            child
            for child in row.children
            if isinstance(child, _Node) and child.tag in {"td", "th"}
        ]
        if not cells or _clean_text(cells[0].text()).casefold() != "wohnung":
            continue

        row_text = _clean_text(row.text())
        legal_form = _clean_text(cells[2].text()) if len(cells) > 2 else row_text
        if "miete" not in legal_form.casefold() or "eigentum" in legal_form.casefold():
            continue

        object_node = row.parent
        while object_node is not None:
            classes = str(object_node.attrs.get("class") or "").split()
            if object_node.tag == "div" and "object" in classes:
                break
            object_node = object_node.parent
        if object_node is None:
            raise RuntimeError("SGN: Angebotsadresse in der Ergebnisliste fehlt")

        object_text = _clean_text(object_node.text())
        address = re.split(
            r"\b\d+\s+Einheiten?\b|\bObjNr\.",
            object_text,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip()
        location = _extract_location(address)
        unit = _clean_text(cells[1].text()) if len(cells) > 1 else ""
        if not unit:
            unit_match = re.search(r"\b(\d+/\S+)", row_text)
            unit = unit_match.group(1) if unit_match else ""

        offer_url = urljoin("https://www.sgn.at/", href)
        if offer_url in seen_urls:
            continue
        seen_urls.add(offer_url)
        room_match = re.search(r"\b(\d[\d.,]*)\s*Zi(?:\.|\b)", row_text, re.I)
        rooms = (
            _parse_number(room_match.group(1))
            if room_match is not None
            else _extract_rooms(row_text)
        )
        title_address = address
        if location:
            title_address = _clean_text(address.replace(location, "", 1)).strip(", ")
        title = f"{title_address} – Top {unit}" if unit else title_address
        offers.append(
            Offer(
                source=source["name"],
                title=title or "Wohnung",
                url=offer_url,
                location=location,
                area_m2=_extract_area(row_text),
                rooms=rooms,
                monthly_cost=_extract_cost(row_text),
                purchase_price=None,
                offer_id=hashlib.sha256(
                    f"{source['id']}|{offer_url}".encode("utf-8")
                ).hexdigest(),
                searchable_text=f"{address} {row_text}",
            )
        )
    return offers


def _lebenswert_title(anchor: _Node, card: str) -> str:
    current: _Node | None = anchor
    for _ in range(5):
        if current is None:
            break
        classes = str(current.attrs.get("class") or "").split()
        if "realty-wrapper" in classes:
            headline = next(
                (node for node in current.descendants() if node.tag == "h3"),
                None,
            )
            if headline is not None and _clean_text(headline.text()):
                return _clean_text(headline.text())
        current = current.parent
    return _title(anchor, card)


def _lebenswert_location(anchor: _Node, card: str) -> str | None:
    current: _Node | None = anchor
    for _ in range(5):
        if current is None:
            break
        classes = str(current.attrs.get("class") or "").split()
        if "realty-wrapper" in classes:
            location_node = next(
                (
                    node
                    for node in current.descendants()
                    if "zip-city" in str(node.attrs.get("class") or "").split()
                ),
                None,
            )
            if location_node is not None:
                return _clean_text(location_node.text()) or None
        current = current.parent
    return _extract_location(card)


def _extract_prices(text: str) -> tuple[float | None, float | None]:
    amount = _extract_cost(text)
    if amount is None:
        return None, None
    folded = text.casefold()
    monthly_terms = ("miete", "mietpreis", "monat", "entgelt", "mietzins")
    purchase_terms = ("kaufpreis", "eigentum", "kaufen")
    if any(term in folded for term in purchase_terms) or (
        amount >= 10_000 and not any(term in folded for term in monthly_terms)
    ):
        return None, amount
    return amount, None


def _parse_frieden_offers(
    source: dict[str, Any],
    page_url: str,
    page: str,
) -> list[Offer]:
    route_match = re.search(
        r"<script\b[^>]*>\s*window\.__ROUTE_DATA__\s*=\s*(\{.*?\})"
        r"\s*;?\s*</script",
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if route_match is None:
        raise RuntimeError("FRIEDEN: Suchergebnisdaten nicht gefunden")
    try:
        route_data = json.loads(route_match.group(1))
    except json.JSONDecodeError as exc:
        raise RuntimeError("FRIEDEN: Ungültige Suchergebnisdaten") from exc

    model = route_data.get("model") if isinstance(route_data, dict) else None
    units = model.get("units") if isinstance(model, dict) else None
    items = units.get("items") if isinstance(units, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("FRIEDEN: Ungültige Suchergebnisstruktur")

    parsed_page = urlsplit(page_url)
    return_url = parsed_page.path
    if parsed_page.query:
        return_url += f"?{parsed_page.query}"

    offers: list[Offer] = []
    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError("FRIEDEN: Ungültiger Wohnungseintrag")
        unit_id = item.get("id")
        if not isinstance(unit_id, (int, str)) or not str(unit_id).isdigit():
            raise RuntimeError("FRIEDEN: Wohnungseintrag ohne gültige ID")
        unit_type = item.get("type")
        if not isinstance(unit_type, dict) or unit_type.get("code") != "Flat":
            continue

        financing_options = item.get("financingOptions")
        if not isinstance(financing_options, list):
            raise RuntimeError("FRIEDEN: Ungültige Finanzierungsdaten")
        is_rental = False
        rent_prices: list[float] = []
        for option in financing_options:
            if not isinstance(option, dict):
                continue
            proposal_type = option.get("proposalType")
            proposal_code = (
                proposal_type.get("code") if isinstance(proposal_type, dict) else None
            )
            if not isinstance(proposal_code, str) or proposal_code.casefold() not in {
                "mietemitgesetzlicherkaufoption",
                "mieteohnekaufoption",
            }:
                continue
            is_rental = True
            payment_demand = option.get("paymentDemand")
            if payment_demand is not None:
                amount = _parse_number(str(payment_demand))
                if amount is not None:
                    rent_prices.append(amount)
        if not is_rental:
            continue

        street = str(item.get("street") or "").strip()
        staircase = str(item.get("staircase") or "").strip()
        floor = str(item.get("floor") or "").strip()
        label = str(item.get("label") or "").strip()
        title_parts = [street]
        if staircase:
            title_parts.append(f"Stiege {staircase}")
        if floor:
            title_parts.append(f"Stock {floor}")
        if label:
            title_parts.append(f"Tür {label}")
        title = _clean_text(" ".join(part for part in title_parts if part))
        if not title:
            title = _clean_text(str(item.get("buildingAddress") or "Wohnung"))

        post_code = str(item.get("postCode") or "").strip()
        city = str(item.get("city") or "").strip()
        location = _clean_text(f"{post_code} {city}") or None
        area_value = item.get("usableArea")
        rooms_value = item.get("numberOfRooms")
        area = _parse_number(str(area_value)) if area_value is not None else None
        rooms = _parse_number(str(rooms_value)) if rooms_value is not None else None
        monthly_cost = min(rent_prices) if rent_prices else None
        offer_url = urljoin(
            page_url,
            f"/immobiliensuche/{unit_id}?{urlencode({'returnUrl': return_url})}",
        )
        identity = "|".join(
            (
                offer_url,
                title.casefold(),
                location or "",
                str(area),
                str(rooms),
                str(monthly_cost),
            )
        )
        offers.append(
            Offer(
                source=source["name"],
                title=title,
                url=offer_url,
                location=location,
                area_m2=area,
                rooms=rooms,
                monthly_cost=monthly_cost,
                purchase_price=None,
                offer_id=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                searchable_text=json.dumps(item, ensure_ascii=False, sort_keys=True),
            )
        )
    return offers


def parse_offers(
    source: dict[str, Any],
    page_url: str,
    page: str,
    room_count: float | None = None,
) -> list[Offer]:
    """Extract listing cards from a source page without executing page scripts."""
    source_id = source["id"]
    if source_id == "sozialbau":
        return _parse_sozialbau_offers(source, page_url, page)
    if source_id == "bauhilfe":
        return _parse_bauhilfe_offers(source, page_url, page)
    if source_id == "sgn":
        return _parse_sgn_offers(source, page_url, page)
    if source_id == "frieden":
        return _parse_frieden_offers(source, page_url, page)

    link_pattern = OFFER_LINKS.get(source_id)
    if link_pattern is None:
        raise ValueError(f"Unbekannter Parser für Quelle {source_id!r}")

    parser = _DocumentParser()
    parser.feed(page)
    offers: list[Offer] = []
    seen_urls: set[str] = set()
    for node in parser.root.descendants():
        if node.tag != "a":
            continue
        href = node.attrs.get("href")
        if not href:
            continue
        absolute_url = urljoin(page_url, href)
        if not link_pattern.search(urlparse(absolute_url).path):
            continue
        if absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)

        card = _offer_card_text(node, source_id)
        if not card:
            continue
        cost, purchase_price = _extract_prices(card)
        if source_id == "siedlungsunion":
            price = _extract_siedlungsunion_cost(node)
            if price is not None:
                if price >= 10_000:
                    cost, purchase_price = None, price
                else:
                    cost, purchase_price = price, None
            if purchase_price is not None or re.search(
                r"\b(?:eigentum\w*|kaufpreis|zu verkaufen)\b",
                card,
                re.IGNORECASE,
            ):
                continue
        if not _should_include(source_id, card, cost):
            continue
        if source_id == "oevw":
            address_match = re.search(
                r"\b\d{4}\s+Wien\s+(.+?)\s+\d[\d.,]*\s*m\s*(?:²|2)\b",
                card,
                re.IGNORECASE,
            )
            title = (
                _clean_text(address_match.group(1))
                if address_match
                else _title(node, card)
            )
        elif source_id == "oesw":
            title = _clean_text(str(node.attrs.get("data-description") or ""))
            if not title:
                title = _clean_text(str(node.attrs.get("data-title2") or ""))
            if not title:
                title = _title(node, card)
        else:
            title = _title(node, card)
        if source_id == "lebenswert":
            title = _lebenswert_title(node, card)
        area = _extract_area(card)
        if source_id == "oesw" and room_count is not None:
            rooms = room_count
        elif source_id == "oevw":
            rooms = _extract_oevw_rooms(card)
        else:
            rooms = _extract_rooms(card)
        rooms_max = (
            None
            if source_id == "oesw" and room_count is not None
            else _extract_rooms_max(card)
        )
        if source_id == "oesw":
            location = _extract_location(
                str(node.attrs.get("data-title") or "")
            ) or _extract_location(card)
        elif source_id == "siedlungsunion":
            location = _extract_siedlungsunion_location(card)
        elif source_id == "lebenswert":
            location = _lebenswert_location(node, card)
        else:
            location = _extract_location(card)
        if source_id == "lebenswert" and purchase_price is not None:
            continue
        identity = "|".join(
            (
                absolute_url,
                title.casefold(),
                location or "",
                str(area),
                str(rooms),
                str(rooms_max),
                str(cost),
                str(purchase_price),
            )
        )
        offer_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        offers.append(
            Offer(
                source=source["name"],
                title=title,
                url=absolute_url,
                location=location,
                area_m2=area,
                rooms=rooms,
                monthly_cost=cost,
                purchase_price=purchase_price,
                offer_id=offer_id,
                searchable_text=card,
                rooms_max=rooms_max,
            )
        )
    return offers


def _parse_sozialbau_offers(
    source: dict[str, Any], page_url: str, page: str
) -> list[Offer]:
    parser = _DocumentParser()
    parser.feed(page)
    offers: list[Offer] = []
    for node in parser.root.descendants():
        classes = str(node.attrs.get("class") or "").split()
        if node.tag != "a" or "stretched-link" not in classes:
            continue
        card = _clean_text(node.text())
        if "zimmer" not in card.casefold() or "finanzierungsbeitrag" not in card.casefold():
            continue

        address = next(
            (
                _clean_text(child.text())
                for child in node.descendants()
                if "flat-address" in str(child.attrs.get("class") or "").split()
            ),
            "",
        )
        title = address or _title(node, card)
        area = _extract_area(card)
        rooms = _extract_rooms(card)
        rooms_max = _extract_rooms_max(card)
        monthly_cost = _extract_cost(card)
        location = _extract_location(address or card)
        identity = "|".join(
            (
                address.casefold(),
                str(area),
                str(rooms),
                str(rooms_max),
                str(monthly_cost),
            )
        )
        offer_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        offers.append(
            Offer(
                source=source["name"],
                title=title,
                url=page_url,
                location=location,
                area_m2=area,
                rooms=rooms,
                monthly_cost=monthly_cost,
                purchase_price=None,
                offer_id=offer_id,
                searchable_text=card,
                rooms_max=rooms_max,
            )
        )
    return offers


def _sozialbau_next_page_action(page: str) -> str | None:
    parser = _DocumentParser()
    parser.feed(page)
    for node in parser.root.descendants():
        if node.tag != "button" or node.attrs.get("title") != "Vor":
            continue
        if "disabled" in node.attrs:
            return None
        match = re.search(r'\bs\s*:\s*"([^"]+)"', node.attrs.get("onclick") or "")
        if match:
            return match.group(1)
        raise RuntimeError("SOZIALBAU: Seitenwechsel-Aktion nicht lesbar")
    return None


def matches_filters(offer: Offer, filters: dict[str, Any]) -> bool:
    locations = filters.get("locations", [])
    if locations and not any(
        re.search(
            rf"(?<!\w){re.escape(str(location).casefold())}(?!\w)",
            (offer.location or "").casefold(),
        )
        for location in locations
    ):
        return False

    numeric_filters = (
        ("min_area_m2", offer.area_m2, lambda actual, limit: actual >= limit),
        ("max_area_m2", offer.area_m2, lambda actual, limit: actual <= limit),
        (
            "min_rooms",
            offer.rooms_max if offer.rooms_max is not None else offer.rooms,
            lambda actual, limit: actual >= limit,
        ),
        ("max_rooms", offer.rooms, lambda actual, limit: actual <= limit),
        (
            "max_monthly_cost",
            offer.monthly_cost,
            lambda actual, limit: actual <= limit,
        ),
        (
            "max_purchase_price",
            offer.purchase_price,
            lambda actual, limit: actual <= limit,
        ),
    )
    for key, actual, compare in numeric_filters:
        limit = filters.get(key)
        if limit is None or (
            key == "max_monthly_cost"
            and (actual is None or offer.ignore_monthly_cost_filter)
        ):
            continue
        if actual is None or not compare(actual, float(limit)):
            return False

    searchable = f"{offer.title} {offer.searchable_text}".casefold()
    if any(str(term).casefold() in searchable for term in filters.get("exclude_keywords", [])):
        return False
    include_keywords = filters.get("include_keywords", [])
    if include_keywords and not any(
        str(term).casefold() in searchable for term in include_keywords
    ):
        return False
    return True


def format_message(offer: Offer, test_run: bool = False) -> str:
    details = [
        f"<b>{html.escape(offer.title)}</b>",
        f"<b>Anbieter:</b> {html.escape(offer.source)}",
    ]
    if offer.location:
        details.append(f"<b>Ort:</b> {html.escape(offer.location)}")
    if offer.area_m2 is not None:
        area = f"{offer.area_m2:g}".replace(".", ",")
        details.append(f"<b>Fläche:</b> {area} m²")
    if offer.rooms is not None:
        room_text = f"{offer.rooms:g}"
        if offer.rooms_max is not None and offer.rooms_max > offer.rooms:
            room_text += f"–{offer.rooms_max:g}"
        details.append(f"<b>Zimmer:</b> {room_text}")
    if offer.monthly_cost is not None:
        german_cost = f"{offer.monthly_cost:,.2f}".replace(",", "\0")
        german_cost = german_cost.replace(".", ",").replace("\0", ".")
        details.append(f"<b>Monatliches Entgelt:</b> € {german_cost}")
    if offer.purchase_price is not None:
        german_price = f"{offer.purchase_price:,.2f}".replace(",", "\0")
        german_price = german_price.replace(".", ",").replace("\0", ".")
        details.append(f"<b>Kaufpreis:</b> € {german_price}")
    link_label = (
        "SOZIALBAU-Angebotsliste öffnen"
        if offer.source == "SOZIALBAU AG"
        else "Zum Angebot"
    )
    details.append(
        f'<a href="{html.escape(offer.url, quote=True)}">'
        f"{html.escape(link_label)}</a>"
    )
    message = "\n".join(details)
    if test_run:
        marker = "-------------TESTRUN----------"
        return f"{marker}\n{message}\n{marker}"
    return message


def _request(
    url: str,
    data: bytes | None = None,
    error_context: str | None = None,
    opener: Any | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout_seconds: int = REQUEST_TIMEOUT_SECONDS,
) -> bytes:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    }
    if extra_headers:
        headers.update(extra_headers)
    request = Request(
        url,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    try:
        response_context = (
            opener.open(request, timeout=timeout_seconds)
            if opener is not None
            else urlopen(request, timeout=timeout_seconds)
        )
        with response_context as response:
            return response.read()
    except HTTPError as exc:
        if error_context != "Telegram API" and exc.code in {408, 504}:
            raise SourceTimeoutError(
                f"HTTP {exc.code} beim Abruf von {error_context or url}"
            ) from exc
        if error_context == "Telegram API":
            try:
                error_payload = json.loads(exc.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                error_payload = None
            if isinstance(error_payload, dict):
                description = error_payload.get("description")
                if isinstance(description, str) and description:
                    raise RuntimeError(
                        f"HTTP {exc.code} bei Telegram API: {description}"
                    ) from None
        raise RuntimeError(
            f"HTTP {exc.code} beim Abruf von {error_context or url}"
        ) from None
    except (URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        message = f"Netzwerkfehler bei {error_context or url}: {reason}"
        if error_context == "Telegram API" and isinstance(
            reason,
            (ConnectionError, TimeoutError),
        ):
            raise TelegramConnectionError(message) from exc
        if _is_timeout_reason(reason):
            raise SourceTimeoutError(message) from exc
        raise RuntimeError(message) from None


def _is_timeout_reason(reason: object) -> bool:
    if isinstance(reason, TimeoutError):
        return True
    if isinstance(reason, OSError):
        if reason.errno == errno.ETIMEDOUT:
            return True
        reason = str(reason)
    return isinstance(reason, str) and (
        "timed out" in reason.casefold() or "timeout" in reason.casefold()
    )


def fetch_source(
    source: dict[str, Any],
    filters: dict[str, Any] | None = None,
) -> list[Offer]:
    if source["id"] == "sozialbau":
        return _fetch_sozialbau(source)
    if source["id"] == "bauhilfe":
        return _fetch_bauhilfe(source)
    if source["id"] == "nhg":
        return _fetch_nhg(source, filters or {})
    if source["id"] == "lebenswert":
        return _fetch_lebenswert(source, filters or {})
    if source["id"] == "sgn":
        return _fetch_sgn(source)
    if source["id"] == "oesw":
        return _fetch_oesw(source)
    if source["id"] == "oevw":
        return _fetch_oevw(source, filters or {})
    if source["id"] == "wohnenat":
        return _fetch_wohnenat_projects(source)
    if source["id"] == "arwag":
        return _fetch_arwag(source, filters or {})
    timeout_seconds = (
        BWSG_REQUEST_TIMEOUT_SECONDS
        if source["id"] == "bwsg"
        else REQUEST_TIMEOUT_SECONDS
    )
    page = _request(source["url"], timeout_seconds=timeout_seconds)
    text = page.decode("utf-8", errors="replace")
    return parse_offers(source, source["url"], text)


def _request_after_pause(
    url: str,
    data: bytes | None = None,
    error_context: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
    return _request(
        url,
        data=data,
        error_context=error_context,
        extra_headers=extra_headers,
    )


def _nhg_search_url(
    source_url: str,
    location: str | None,
    filters: dict[str, Any],
) -> str:
    parsed = urlsplit(source_url)
    parameters = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in {"city", "rechtsform", "rooms", "rent"}
    ]
    if location:
        city = re.sub(r"^\d{4}\s+", "", str(location)).strip()
        parameters.append(("city", city))
    parameters.append(("rechtsform", "miete"))
    minimum_rooms = filters.get("min_rooms")
    if minimum_rooms is not None:
        first_room = max(1, int(float(minimum_rooms)))
        room_options = [str(room) for room in range(first_room, 4)]
        if first_room <= 4:
            room_options.append("4")
        if room_options:
            parameters.append(("rooms", "+".join(room_options)))
    maximum_cost = filters.get("max_monthly_cost")
    if maximum_cost is not None:
        parameters.append(("rent", str(int(float(maximum_cost)))))
    return urlunsplit(parsed._replace(query=urlencode(parameters), fragment=""))


def _nhg_projects(
    page_url: str,
    page: str,
    locations: list[Any],
) -> list[tuple[str, str, str | None]]:
    parser = _DocumentParser()
    parser.feed(page)
    projects: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    for anchor in parser.root.descendants():
        href = anchor.attrs.get("href") if anchor.tag == "a" else None
        if not href or "/Projekte/Details/" not in str(href):
            continue
        project_url = urljoin(page_url, str(href))
        query = dict(parse_qsl(urlsplit(project_url).query))
        project_id = query.get("id")
        if not project_id or project_id in seen:
            continue
        card = _clean_text(anchor.parent.text()) if anchor.parent else ""
        location = _extract_location(card)
        if locations and location and not any(
            re.search(
                rf"(?<!\w){re.escape(str(requested).casefold())}(?!\w)",
                location.casefold(),
            )
            for requested in locations
        ):
            continue
        seen.add(project_id)
        projects.append((project_url, project_id, location))
    return projects


def _parse_nhg_project_offers(
    source: dict[str, Any],
    project_url: str,
    project_id: str,
    project_location: str | None,
    page: str,
) -> list[Offer]:
    parser = _DocumentParser()
    parser.feed(page)
    offers: list[Offer] = []
    for header in parser.root.descendants():
        classes = str(header.attrs.get("class") or "").split()
        top_id = header.attrs.get("data-top-id") if header.tag == "header" else None
        if "dropdown__head" not in classes or not top_id:
            continue

        dropdown = header.parent
        if dropdown is None or "dropdown" not in str(
            dropdown.attrs.get("class") or ""
        ).split():
            raise RuntimeError(f"NHG: Status für Top {top_id} nicht lesbar")
        body = next(
            (
                node
                for node in dropdown.descendants()
                if "dropdown__body" in str(node.attrs.get("class") or "").split()
            ),
            None,
        )
        if body is None:
            raise RuntimeError(f"NHG: Status für Top {top_id} fehlt")
        status = _clean_text(body.text()).casefold()
        if (
            "reserviert" in status
            or re.search(r"\bnicht\s+verfügbar\b", status)
            or "verfügbar" not in status
        ):
            continue

        title_node = next(
            (
                node
                for node in header.descendants()
                if "dropdown__title" in str(node.attrs.get("class") or "").split()
            ),
            None,
        )
        if title_node is None:
            raise RuntimeError(f"NHG: Objektdaten für Top {top_id} fehlen")
        parts = [
            _clean_text(child.text())
            for child in title_node.children
            if isinstance(child, _Node) and _clean_text(child.text())
        ]
        details = parts[0] if parts else _clean_text(title_node.text())
        address = parts[1] if len(parts) > 1 else ""
        top_name = parts[2] if len(parts) > 2 else f"Top {top_id}"
        title = _clean_text(f"{address} – {top_name}") if address else top_name
        query = [
            (key, value)
            for key, value in parse_qsl(
                urlsplit(project_url).query,
                keep_blank_values=True,
            )
            if key != "topId"
        ]
        query.append(("topId", str(top_id)))
        offer_url = urlunsplit(
            urlsplit(project_url)._replace(query=urlencode(query), fragment="")
        )
        offers.append(
            Offer(
                source=source["name"],
                title=title,
                url=offer_url,
                location=_extract_location(address) or project_location,
                area_m2=_extract_area(details),
                rooms=_extract_rooms(details),
                monthly_cost=_extract_cost(details),
                purchase_price=None,
                offer_id=hashlib.sha256(
                    f"{source['id']}|{project_id}|{top_id}".encode("utf-8")
                ).hexdigest(),
                searchable_text=f"{details} {address} {status}",
            )
        )
    return offers


def _fetch_nhg(
    source: dict[str, Any],
    filters: dict[str, Any],
) -> list[Offer]:
    locations = filters.get("locations", [])
    search_locations: list[Any] = list(locations) if locations else [None]
    projects: list[tuple[str, str, str | None]] = []
    seen_projects: set[str] = set()
    requests_made = 0
    for location in search_locations:
        if requests_made:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        search_url = _nhg_search_url(source["url"], location, filters)
        page = _request(search_url, error_context="NHG-Suche").decode(
            "utf-8", errors="replace"
        )
        requests_made += 1
        for project in _nhg_projects(search_url, page, locations):
            if project[1] not in seen_projects:
                seen_projects.add(project[1])
                projects.append(project)

    offers: list[Offer] = []
    for project_url, project_id, project_location in projects:
        if requests_made:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        page = _request(
            project_url,
            error_context=f"NHG-Projekt {project_id}",
        ).decode("utf-8", errors="replace")
        requests_made += 1
        offers.extend(
            _parse_nhg_project_offers(
                source,
                project_url,
                project_id,
                project_location,
                page,
            )
        )
    return offers


def _lebenswert_form_value(
    parser: _DocumentParser,
    name: str,
    desired_label: str | None = None,
) -> str | None:
    for select in parser.root.descendants():
        if select.tag != "select" or select.attrs.get("name") != name:
            continue
        for option in select.descendants():
            if option.tag != "option" or not option.attrs.get("value"):
                continue
            label = _clean_text(option.text())
            if desired_label is None or label.casefold() == desired_label.casefold():
                return str(option.attrs["value"])
    return None


def _lebenswert_result_pages(first_url: str, first_page: str) -> list[tuple[str, str]]:
    pages = [(first_url, first_page)]
    seen = {first_url}
    next_url = first_url
    next_page = first_page
    for _ in range(MAX_LEBENSWERT_PAGES - 1):
        parser = _DocumentParser()
        parser.feed(next_page)
        page_path = urlsplit(next_url).path.rstrip("/")
        candidate = None
        for anchor in parser.root.descendants():
            href = anchor.attrs.get("href") if anchor.tag == "a" else None
            if not href:
                continue
            absolute_url = urljoin(next_url, str(href))
            parsed = urlsplit(absolute_url)
            if (
                parsed.path.rstrip("/") == page_path
                and "from" in dict(parse_qsl(parsed.query))
                and absolute_url not in seen
            ):
                candidate = absolute_url
                break
        if candidate is None:
            break
        page = _request_after_pause(
            candidate,
            error_context="Lebenswert-Wohnungssuche",
        ).decode("utf-8", errors="replace")
        seen.add(candidate)
        pages.append((candidate, page))
        next_url, next_page = candidate, page
    return pages


def _fetch_lebenswert(
    source: dict[str, Any],
    filters: dict[str, Any],
) -> list[Offer]:
    search_page = _request(source["url"], error_context="Lebenswert-Suchformular")
    parser = _DocumentParser()
    parser.feed(search_page.decode("utf-8", errors="replace"))
    form = next(
        (
            node
            for node in parser.root.descendants()
            if node.tag == "form"
            and "/search/" in str(node.attrs.get("action") or "")
        ),
        None,
    )
    if form is None:
        raise RuntimeError("Lebenswert: Suchformular nicht gefunden")

    action = urljoin(source["url"], str(form.attrs["action"]))
    apartment_type = _lebenswert_form_value(
        parser,
        "f[all][realty_type][]",
        "Wohnung",
    )
    if apartment_type is None:
        raise RuntimeError("Lebenswert: Wohnungsfilter nicht gefunden")

    form_values = [
        ("f[all][marketing_type]", "rent"),
        ("f[all][realty_type][]", apartment_type),
    ]
    maximum_cost = filters.get("max_monthly_cost")
    if maximum_cost is not None:
        form_values.append(("f[all][price][max]", str(int(float(maximum_cost)))))
    minimum_rooms = filters.get("min_rooms")
    if minimum_rooms is not None:
        form_values.append(("f[all][rooms][min]", str(int(float(minimum_rooms)))))
    for key in ("min_area_m2", "max_area_m2"):
        if filters.get(key) is not None:
            bound = "min" if key == "min_area_m2" else "max"
            form_values.append(
                (f"f[all][living_area][{bound}]", str(int(float(filters[key]))))
            )

    locations = filters.get("locations", [])
    state_value = None
    if len(locations) == 1:
        requested_location = re.sub(r"^\d{4}\s+", "", str(locations[0])).strip()
        state_value = _lebenswert_form_value(
            parser,
            "f[all][federal_state]",
            requested_location,
        )
    if state_value:
        form_values.append(("f[all][federal_state]", state_value))

    response = _request_after_pause(
        action,
        data=urlencode(form_values).encode("utf-8"),
        error_context="Lebenswert-Suchfilter",
        extra_headers={
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    try:
        result = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Lebenswert: Ungültige Suchfilter-Antwort") from exc
    if not isinstance(result, dict) or not isinstance(result.get("target"), str):
        raise RuntimeError("Lebenswert: Suchfilter-Antwort enthält keine Zielseite")

    results_url = urljoin(source["url"], result["target"])
    results_page = _request_after_pause(
        results_url,
        error_context="Lebenswert-Wohnungssuche",
    ).decode("utf-8", errors="replace")
    offers: list[Offer] = []
    seen: set[str] = set()
    for page_url, page in _lebenswert_result_pages(results_url, results_page):
        for offer in parse_offers(source, page_url, page):
            if offer.offer_id not in seen:
                seen.add(offer.offer_id)
                offers.append(offer)
    return offers


def _fetch_bauhilfe(source: dict[str, Any]) -> list[Offer]:
    page = _request(source["url"], error_context="Bauhilfe-Angebotsliste").decode(
        "utf-8", errors="replace"
    )
    listings = parse_offers(source, source["url"], page)
    offers: list[Offer] = []
    for listing in listings:
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        detail_page = _request(
            listing.url,
            error_context=f"Bauhilfe-Angebot {listing.url}",
        ).decode("utf-8", errors="replace")
        detail_parser = _DocumentParser()
        detail_parser.feed(detail_page)
        text = _clean_text(detail_parser.root.text())
        rent_match = re.search(
            r"monatliche\s+Belastung\s*:?\s*(?:€\s*)?"
            r"([\d. ]+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
            text,
            re.IGNORECASE,
        )
        monthly_cost = (
            _parse_number(rent_match.group(1))
            if rent_match is not None
            else None
        )
        heading = next(
            (
                _clean_text(node.text())
                for node in detail_parser.root.descendants()
                if node.tag in {"h1", "h2"} and _clean_text(node.text())
            ),
            listing.title,
        )
        offers.append(
            Offer(
                source=listing.source,
                title=heading,
                url=listing.url,
                location=_extract_location(text) or listing.location,
                area_m2=_extract_area(text),
                rooms=_extract_rooms(text),
                monthly_cost=monthly_cost,
                purchase_price=None,
                offer_id=listing.offer_id,
                searchable_text=text,
            )
        )
    return offers


def _fetch_sgn(source: dict[str, Any]) -> list[Offer]:
    page = _request(source["url"], error_context="SGN-Angebotsliste").decode(
        "utf-8", errors="replace"
    )
    return parse_offers(source, source["url"], page)


def _decode_arwag_response(payload: bytes, endpoint: str) -> dict[str, Any]:
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"ARWAG: Ungültige JSON-Antwort für {endpoint}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"ARWAG: Ungültige Antwortstruktur für {endpoint}")
    return data


def _parse_arwag_offer(
    source: dict[str, Any],
    page_url: str,
    marketing_type: str,
    listing_id: str,
    view_html: str,
) -> Offer:
    parser = _DocumentParser()
    parser.feed(view_html)
    card = next(
        (
            node
            for node in parser.root.descendants()
            if node.tag == "div"
            and "app-ObjectBlockEntry" in str(node.attrs.get("class") or "").split()
        ),
        None,
    )
    if card is None:
        raise RuntimeError(f"ARWAG: Objektkarte für Angebot {listing_id} fehlt")

    card_nodes = card.descendants()
    card_text = _clean_text(card.text())
    headline = next(
        (
            node
            for node in card_nodes
            if node.tag == "h3"
            and "app-ObjectBlockEntry-headline"
            in str(node.attrs.get("class") or "").split()
        ),
        None,
    )
    if headline is None or not _clean_text(headline.text()):
        raise RuntimeError(f"ARWAG: Überschrift für Angebot {listing_id} fehlt")

    target_link_class = (
        "app-ObjectBlockEntry-if-marketingTypeRentToBuy"
        if marketing_type == "rentToBuy"
        else "app-ObjectBlockEntry-ifNot-marketingTypeRentToBuy"
    )
    detail_link = next(
        (
            node
            for node in card_nodes
            if node.tag == "a"
            and target_link_class in str(node.attrs.get("class") or "").split()
        ),
        None,
    )
    href = detail_link.attrs.get("href") if detail_link is not None else None
    if not href:
        raise RuntimeError(
            f"ARWAG: Detail-Link für {marketing_type}-Angebot {listing_id} fehlt"
        )
    offer_url = urljoin(page_url, href)
    if not OFFER_LINKS["arwag"].search(urlparse(offer_url).path):
        raise RuntimeError(f"ARWAG: Ungültiger Detail-Link für Angebot {listing_id}")

    address = next(
        (
            node
            for node in card_nodes
            if node.tag == "p"
            and "app-ObjectBlockEntry-address"
            in str(node.attrs.get("class") or "").split()
        ),
        None,
    )
    address_text = _clean_text(address.text()) if address is not None else card_text
    monthly_cost, purchase_price = _extract_prices(card_text)
    offer_type = "Mietkauf" if marketing_type == "rentToBuy" else "Miete"
    identity = f"{source['id']}|{marketing_type}|{listing_id}"
    return Offer(
        source=source["name"],
        title=_clean_text(headline.text()),
        url=offer_url,
        location=_extract_location(address_text),
        area_m2=_extract_area(card_text),
        rooms=_extract_rooms(card_text),
        monthly_cost=monthly_cost,
        purchase_price=purchase_price,
        offer_id=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        searchable_text=f"{card_text} {offer_type}",
        ignore_monthly_cost_filter=True,
    )


def _fetch_arwag(
    source: dict[str, Any],
    filters: dict[str, Any],
) -> list[Offer]:
    search_urls = source.get("urls")
    if not isinstance(search_urls, dict):
        raise RuntimeError("ARWAG: Such-URLs für Miete und Mietkauf fehlen")
    minimum_rooms = filters.get("min_rooms")
    room_count_min = 0 if minimum_rooms is None else int(float(minimum_rooms))
    offers: list[Offer] = []
    requests_made = 0

    for marketing_type, search_kind in (
        ("rent", "miete"),
        ("rentToBuy", "mietkauf"),
    ):
        page_url = search_urls.get(search_kind)
        if not isinstance(page_url, str) or not page_url:
            raise RuntimeError(f"ARWAG: Such-URL für {search_kind} fehlt")
        context = {
            "filter_marketingType": marketing_type,
            "filter_occupancy": "residential",
            "filter_outdoorArea": False,
            "filter_parkingOption": False,
            "filter_purchasePrice_max": None,
            "filter_downPayment_max": None,
            "filter_totalRent_max": None,
            "filter_roomCount_min": room_count_min,
            "filter_area_min": 0,
            "filter_projectState": "any",
            "filter_zip": [],
        }
        context_json = json.dumps(context, separators=(",", ":"))
        if requests_made:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        load_url = urljoin(page_url, "/immobiliensuche/lazylist/load/Realties")
        load_payload = _request(
            f"{load_url}?{urlencode({'context': context_json, 'ids': '[]'})}",
            error_context=f"ARWAG {marketing_type}-Suchergebnisliste",
        )
        requests_made += 1
        loaded = _decode_arwag_response(
            load_payload,
            f"{marketing_type}-Suchergebnisliste",
        )
        listings = loaded.get("list")
        if not isinstance(listings, list):
            raise RuntimeError(
                f"ARWAG: Ungültige Ergebnisliste für {marketing_type}"
            )
        if not listings:
            continue

        view_tokens: list[str] = []
        listing_ids: list[str] = []
        for listing in listings:
            if not isinstance(listing, dict):
                raise RuntimeError(
                    f"ARWAG: Ungültiger Eintrag in der {marketing_type}-Ergebnisliste"
                )
            listing_id = listing.get("id")
            view_token = listing.get("viewToken")
            if not isinstance(listing_id, (int, str)) or not isinstance(
                view_token,
                str,
            ):
                raise RuntimeError(
                    f"ARWAG: Unvollständiger Eintrag in der {marketing_type}-Ergebnisliste"
                )
            listing_ids.append(str(listing_id))
            view_tokens.append(view_token)

        time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        view_url = urljoin(page_url, "/immobiliensuche/lazylist/view/Realties")
        view_tokens_json = json.dumps(view_tokens, separators=(",", ":"))
        view_query = urlencode(
            {
                "context": context_json,
                "viewTokens": view_tokens_json,
                "viewType": "default",
            }
        )
        view_payload = _request(
            f"{view_url}?{view_query}",
            error_context=f"ARWAG {marketing_type}-Objektdaten",
        )
        requests_made += 1
        view_data = _decode_arwag_response(
            view_payload,
            f"{marketing_type}-Objektdaten",
        )
        views = view_data.get("views")
        if not isinstance(views, list):
            raise RuntimeError(f"ARWAG: Ungültige Objektdaten für {marketing_type}")
        views_by_id = {
            str(view.get("id")): view
            for view in views
            if isinstance(view, dict) and view.get("id") is not None
        }
        for listing_id in listing_ids:
            view = views_by_id.get(listing_id)
            view_html = view.get("view") if view is not None else None
            if not isinstance(view_html, str):
                raise RuntimeError(
                    f"ARWAG: Objektdaten für Angebot {listing_id} fehlen"
                )
            offers.append(
                _parse_arwag_offer(
                    source,
                    page_url,
                    marketing_type,
                    listing_id,
                    view_html,
                )
            )
    return offers


def _fetch_oevw(
    source: dict[str, Any],
    filters: dict[str, Any],
) -> list[Offer]:
    page_url = source["url"]
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    page = _request(page_url, opener=opener).decode("utf-8", errors="replace")
    csrf_match = re.search(r'\bcsrfToken\s*=\s*"([^"]+)"', page)
    if csrf_match is None:
        raise RuntimeError("ÖVW: CSRF-Token auf der Suchseite nicht gefunden")

    minimum_rooms = filters.get("min_rooms")
    maximum_rooms = filters.get("max_rooms")
    room_options = ((1, 1, "1"), (2, 2, "2"), (3, 3, "3"), (4, None, "more"))
    selected_rooms = [
        key
        for minimum, maximum, key in room_options
        if (minimum_rooms is None or maximum is None or maximum >= float(minimum_rooms))
        and (maximum_rooms is None or minimum <= float(maximum_rooms))
    ]

    def filter_value(key: str) -> str:
        value = filters.get(key)
        return "" if value is None else format(float(value), "g")

    site_filters = {
        "unittypes": "apartment",
        "legalform": "rent",
        "zips": "",
        "rooms": selected_rooms,
        "area_from": filter_value("min_area_m2"),
        "area_to": filter_value("max_area_m2"),
        "price_to": filter_value("max_monthly_cost"),
        "available_immediately": "1",
        "only_new": "",
    }
    time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
    response = _request(
        urljoin(page_url, "/suche/filter"),
        data=json.dumps(site_filters).encode("utf-8"),
        error_context="ÖVW-Suchfilter",
        opener=opener,
        extra_headers={
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf_match.group(1),
            "X-Requested-With": "XMLHttpRequest",
            "Referer": page_url,
        },
    ).decode("utf-8", errors="replace")
    _, separator, results_html = response.partition(";")
    if not separator:
        raise RuntimeError("ÖVW: Ungültige Antwort des Suchfilters")
    return parse_offers(source, page_url, results_html)


def _fetch_wohnenat_projects(source: dict[str, Any]) -> list[Offer]:
    page_url = source["url"]
    page = _request(page_url).decode("utf-8", errors="replace")
    parser = _DocumentParser()
    parser.feed(page)
    projects: list[Offer] = []
    seen_urls: set[str] = set()
    for node in parser.root.descendants():
        classes = str(node.attrs.get("class") or "").split()
        href = node.attrs.get("href")
        if node.tag != "a" or "app-SearchResultBlock-Result" not in classes or not href:
            continue
        project_url = urljoin(page_url, href)
        if not OFFER_LINKS["wohnenat"].search(urlparse(project_url).path):
            continue
        if project_url in seen_urls:
            continue
        seen_urls.add(project_url)

        card = _clean_text(node.text())
        units_match = re.search(r"\b(\d+)\s+Wohnungen?\b", card, re.IGNORECASE)
        if units_match is None:
            raise RuntimeError(
                f"wohnen.at: Wohnungsanzahl im Projekt nicht erkannt: {project_url}"
            )
        headline = next(
            (child for child in node.descendants() if child.tag == "h3"),
            None,
        )
        headline_spans = (
            [
                child
                for child in headline.descendants()
                if child.tag == "span"
                and "app-if-sr"
                not in str(child.attrs.get("class") or "").split()
            ]
            if headline is not None
            else []
        )
        title = (
            _clean_text(headline_spans[-1].text())
            if headline_spans
            else _title(node, card)
        )
        location = _extract_location(card)
        identity = hashlib.sha256(project_url.encode("utf-8")).hexdigest()
        projects.append(
            Offer(
                source=source["name"],
                title=title,
                url=project_url,
                location=location,
                area_m2=None,
                rooms=None,
                monthly_cost=None,
                purchase_price=None,
                offer_id=identity,
                searchable_text=card,
                project_units=int(units_match.group(1)),
            )
        )
    return projects


def _fetch_wohnenat_units(project: Offer) -> list[Offer]:
    page = _request(project.url).decode("utf-8", errors="replace")
    parser = _DocumentParser()
    parser.feed(page)
    required_headers = {"stiege/top", "zimmer", "fläche", "miete"}
    for table in (node for node in parser.root.descendants() if node.tag == "table"):
        rows = [node for node in table.descendants() if node.tag == "tr"]
        row_cells = [
            [
                child
                for child in row.children
                if isinstance(child, _Node) and child.tag in {"td", "th"}
            ]
            for row in rows
        ]
        header_index = next(
            (
                index
                for index, cells in enumerate(row_cells)
                if required_headers.issubset(
                    {_clean_text(cell.text()).casefold() for cell in cells}
                )
            ),
            None,
        )
        if header_index is None:
            continue
        headers = [_clean_text(cell.text()).casefold() for cell in row_cells[header_index]]
        column_indexes = {
            header: headers.index(header)
            for header in required_headers
        }
        offers: list[Offer] = []
        for cells in row_cells[header_index + 1:]:
            if len(cells) != len(headers):
                continue
            values = [_clean_text(cell.text()) for cell in cells]
            unit_title = values[column_indexes["stiege/top"]]
            if not unit_title:
                continue
            rooms = _extract_oevw_rooms(values[column_indexes["zimmer"]])
            area = _extract_area(values[column_indexes["fläche"]])
            monthly_cost = _extract_cost(values[column_indexes["miete"]])
            identity = "|".join(
                (
                    project.url,
                    unit_title.casefold(),
                    str(rooms),
                    str(area),
                    str(monthly_cost),
                )
            )
            offers.append(
                Offer(
                    source=project.source,
                    title=f"{project.title} – {unit_title}",
                    url=project.url,
                    location=project.location,
                    area_m2=area,
                    rooms=rooms,
                    monthly_cost=monthly_cost,
                    purchase_price=None,
                    offer_id=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                    searchable_text=" ".join(values),
                )
            )
        if project.project_units is not None and len(offers) != project.project_units:
            raise RuntimeError(
                f"wohnen.at: Projekt {project.title!r} meldet "
                f"{project.project_units} Wohnungen, Tabelle enthält {len(offers)}"
            )
        return offers
    raise RuntimeError(f"wohnen.at: Wohnungstabelle nicht gefunden: {project.url}")


def _wohnenat_project_state_prefix(project: Offer) -> str:
    return f"__wohnenat_project__{project.offer_id}:"


def _fetch_changed_wohnenat_units(
    projects: list[Offer],
    state: dict[str, str],
    dry_run: bool,
    notify_existing: bool,
) -> list[Offer]:
    baseline_key = "__source_initialized__wohnenat"
    if baseline_key not in state and not dry_run and not notify_existing:
        timestamp = datetime.now(timezone.utc).isoformat()
        for project in projects:
            if project.project_units is None:
                raise RuntimeError("wohnen.at: Projekt ohne Wohnungsanzahl")
            state[_wohnenat_project_state_prefix(project) + str(project.project_units)] = timestamp
        state[baseline_key] = timestamp
        print("wohnen.at: Ausgangsbestand gespeichert; keine Erstbenachrichtigungen")
        return []

    offers: list[Offer] = []
    for project in projects:
        if project.project_units is None:
            raise RuntimeError("wohnen.at: Projekt ohne Wohnungsanzahl")
        prefix = _wohnenat_project_state_prefix(project)
        state_key = prefix + str(project.project_units)
        previous_keys = [key for key in state if key.startswith(prefix)]
        changed = state_key not in state
        if not changed and not notify_existing:
            state[state_key] = datetime.now(timezone.utc).isoformat()
            continue
        for key in previous_keys:
            if key != state_key:
                del state[key]
        state[state_key] = datetime.now(timezone.utc).isoformat()
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        offers.extend(_fetch_wohnenat_units(project))
    state[baseline_key] = datetime.now(timezone.utc).isoformat()
    return offers


def _fetch_oesw(source: dict[str, Any]) -> list[Offer]:
    page_url = urlsplit(source["url"])
    base_parameters = [
        (key, value)
        for key, value in parse_qsl(page_url.query, keep_blank_values=True)
        if key != "rooms"
    ]
    offers: list[Offer] = []
    seen_offer_ids: set[str] = set()
    for index, room_count in enumerate((3, 4)):
        if index:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        request_url = urlunsplit(
            page_url._replace(
                query=urlencode(base_parameters + [("rooms", str(room_count))]),
                fragment="",
            )
        )
        page = _request(request_url).decode("utf-8", errors="replace")
        if "keine passenden immobilien gefunden" in page.casefold():
            continue
        for offer in parse_offers(
            source,
            request_url,
            page,
            room_count=float(room_count),
        ):
            if offer.offer_id not in seen_offer_ids:
                offers.append(offer)
                seen_offer_ids.add(offer.offer_id)
    return offers


def _fetch_sozialbau(source: dict[str, Any]) -> list[Offer]:
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    page_url = source["url"]
    initial_page = _request(page_url, opener=opener).decode("utf-8", errors="replace")
    parser = _DocumentParser()
    parser.feed(initial_page)

    menu_form = next(
        (
            node
            for node in parser.root.descendants()
            if node.tag == "form" and node.attrs.get("id") == "menuform"
        ),
        None,
    )
    if menu_form is None:
        raise RuntimeError("SOZIALBAU: Navigationsformular nicht gefunden")
    view_state = next(
        (
            node.attrs.get("value")
            for node in menu_form.descendants()
            if node.tag == "input"
            and node.attrs.get("name") == "javax.faces.ViewState"
        ),
        None,
    )
    if not view_state:
        raise RuntimeError("SOZIALBAU: JSF-ViewState nicht gefunden")

    menu_action = next(
        (
            node.attrs.get("onclick")
            for node in parser.root.descendants()
            if node.tag == "a"
            and _clean_text(node.text()).casefold() == "sofort verfügbar"
        ),
        None,
    )
    component_match = re.search(r'\bs\s*:\s*"([^"]+)"', menu_action or "")
    if not component_match:
        raise RuntimeError("SOZIALBAU: Menüaktion „Sofort verfügbar“ nicht gefunden")
    component_id = component_match.group(1)

    def request_update(action: str, form_name: str, state: str) -> tuple[str, str]:
        payload = urlencode(
            {
                "javax.faces.partial.ajax": "true",
                "javax.faces.source": action,
                "javax.faces.partial.execute": action,
                "javax.faces.partial.render": "f1:ajax-main",
                form_name: form_name,
                action: action,
                "javax.faces.ViewState": state,
            }
        ).encode("utf-8")
        response = _request(
            page_url,
            data=payload,
            error_context="SOZIALBAU Angebotsliste",
            opener=opener,
            extra_headers={
                "Faces-Request": "partial/ajax",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": page_url,
            },
        ).decode("utf-8", errors="replace")
        try:
            partial_response = ET.fromstring(response)
        except ET.ParseError as exc:
            raise RuntimeError("SOZIALBAU: Ungültige AJAX-Antwort") from exc
        update = partial_response.find(".//update[@id='f1:ajax-main']")
        new_state = next(
            (
                node.text
                for node in partial_response.findall(".//update")
                if "ViewState" in str(node.attrib.get("id", ""))
                and node.text
            ),
            None,
        )
        if update is None or not update.text or not new_state:
            raise RuntimeError("SOZIALBAU: Angebotsliste oder ViewState fehlt")
        return update.text, new_state

    time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
    page, view_state = request_update(component_id, "menuform", view_state)
    offers: list[Offer] = []
    seen_pages: set[str] = set()
    for page_index in range(MAX_SOZIALBAU_PAGES):
        fingerprint = hashlib.sha256(page.encode("utf-8")).hexdigest()
        if fingerprint in seen_pages:
            raise RuntimeError("SOZIALBAU: Pagination wiederholt eine Ergebnisseite")
        seen_pages.add(fingerprint)
        offers.extend(parse_offers(source, page_url, page))

        if page_index + 1 == MAX_SOZIALBAU_PAGES:
            return offers
        next_action = _sozialbau_next_page_action(page)
        if next_action is None:
            return offers
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS)
        page, view_state = request_update(next_action, "f1", view_state)
    return offers


def send_telegram(message: str, token: str, chat_id: str) -> None:
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
    ).encode("utf-8")
    attempt = 1
    while True:
        try:
            response = _request(
                endpoint,
                payload,
                error_context="Telegram API",
                extra_headers={"Content-Type": "application/json"},
            )
        except TelegramConnectionError as exc:
            if attempt >= TELEGRAM_MAX_ATTEMPTS:
                raise
            delay = TELEGRAM_RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
            print(
                f"{exc}; erneuter Versuch {attempt + 1}/"
                f"{TELEGRAM_MAX_ATTEMPTS} in {delay:g}s.",
                file=sys.stderr,
            )
            time.sleep(delay)
            attempt += 1
        else:
            break
    try:
        result = json.loads(response)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Telegram lieferte eine ungültige API-Antwort") from exc
    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram lehnte die Nachricht ab: {result.get('description', 'unbekannter Fehler')}"
        )


def parse_telegram_chat_ids(
    chat_ids_value: str | None, legacy_chat_id: str | None = None
) -> tuple[str, ...]:
    raw_value = chat_ids_value or legacy_chat_id or ""
    return tuple(
        dict.fromkeys(
            chat_id
            for chat_id in re.split(r"[\s,;]+", raw_value.strip())
            if chat_id
        )
    )


def _delivery_state_key(offer_id: str, chat_id: str) -> str:
    fingerprint = hashlib.sha256(
        f"{offer_id}\0{chat_id}".encode("utf-8")
    ).hexdigest()
    return f"delivery-{fingerprint}"


def _load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Statusdatei {path} kann nicht gelesen werden: {exc}") from exc
    if not isinstance(data, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in data.items()
    ):
        raise RuntimeError(f"Ungültiges Format in Statusdatei {path}")
    return data


def _save_state(path: Path, state: dict[str, str]) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_STATE_AGE_DAYS)
    current: dict[str, str] = {}
    for offer_id, timestamp in state.items():
        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError:
            continue
        if parsed.tzinfo is not None and parsed >= cutoff:
            current[offer_id] = timestamp
    if len(current) > MAX_STATE_ENTRIES:
        current = dict(
            sorted(current.items(), key=lambda item: item[1])[-MAX_STATE_ENTRIES:]
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(current, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def _vienna_local_time(now: datetime | None = None) -> datetime:
    utc_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    year = utc_now.year
    march_last_day = calendar.monthrange(year, 3)[1]
    october_last_day = calendar.monthrange(year, 10)[1]
    dst_start_day = march_last_day - (
        datetime(year, 3, march_last_day).weekday() + 1
    ) % 7
    dst_end_day = october_last_day - (
        datetime(year, 10, october_last_day).weekday() + 1
    ) % 7
    dst_start = datetime(year, 3, dst_start_day, 1, tzinfo=timezone.utc)
    dst_end = datetime(year, 10, dst_end_day, 1, tzinfo=timezone.utc)
    offset_hours = 2 if dst_start <= utc_now < dst_end else 1
    return utc_now.replace(tzinfo=None) + timedelta(hours=offset_hours)


def is_operating_time(now: datetime | None = None) -> bool:
    local_now = _vienna_local_time(now)
    return local_now.weekday() < 5 and 6 <= local_now.hour <= 20


def run(
    config_path: Path,
    state_path: Path,
    dry_run: bool = False,
    force: bool = False,
    notify_existing: bool = False,
) -> int:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Konfiguration {config_path} kann nicht gelesen werden: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("sources"), list):
        raise RuntimeError("Die Konfiguration muss eine Liste 'sources' enthalten")

    if not dry_run and not force and not is_operating_time():
        print("Außerhalb des Wiener Zeitfensters (Mo-Fr, 06:00-20:59); kein Abruf.")
        return 0

    state = _load_state(state_path)
    initial_run = STATE_INITIALIZED_KEY not in state
    filters = config.get("filters", {})
    if not isinstance(filters, dict):
        raise RuntimeError("'filters' muss ein JSON-Objekt sein")

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or None
    chat_ids = parse_telegram_chat_ids(
        os.environ.get("TELEGRAM_CHAT_IDS"),
        os.environ.get("TELEGRAM_CHAT_ID"),
    )
    if not dry_run and (not token or not chat_ids):
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN und TELEGRAM_CHAT_IDS müssen gesetzt sein "
            "(TELEGRAM_CHAT_ID wird als Einzel-Empfänger weiterhin unterstützt)"
        )

    last_request = 0.0
    last_telegram_send: dict[str, float] = {}
    state_changed = False
    for source in config["sources"]:
        if state_changed and not dry_run:
            _save_state(state_path, state)
            state_changed = False
        if not source.get("enabled", True):
            print(f"Übersprungen: {source['name']} — {source.get('note', 'deaktiviert')}")
            continue
        source_started = time.monotonic()
        wait = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - last_request)
        if last_request and wait > 0:
            time.sleep(wait)
        fetch_started = time.monotonic()
        try:
            offers = fetch_source(source, filters)
        except SourceTimeoutError as exc:
            last_request = time.monotonic()
            print(
                f"{source['name']}: Zeitüberschreitung nach "
                f"{time.monotonic() - source_started:.1f}s; "
                f"Quelle wird übersprungen: {exc}",
                flush=True,
            )
            continue
        if source["id"] == "wohnenat":
            previous_state = state.copy()
            try:
                offers = _fetch_changed_wohnenat_units(
                    offers,
                    state,
                    dry_run,
                    notify_existing,
                )
            except SourceTimeoutError as exc:
                state = previous_state
                last_request = time.monotonic()
                print(
                    f"{source['name']}: Zeitüberschreitung nach "
                    f"{time.monotonic() - source_started:.1f}s; "
                    f"Quelle wird übersprungen: {exc}",
                    flush=True,
                )
                continue
        print(
            f"{source['name']}: Abrufzeit "
            f"{time.monotonic() - fetch_started:.1f}s",
            flush=True,
        )
        last_request = time.monotonic()
        filter_results = [
            (offer, matches_filters(offer, filters))
            for offer in offers
        ]
        matching_count = sum(1 for _, matches in filter_results if matches)
        print(f"{source['name']}: {matching_count} passende Angebote gefunden")
        for offer, matches in filter_results:
            if offer.offer_id in state and not notify_existing:
                continue
            if initial_run and not dry_run and not notify_existing:
                if matches:
                    print(
                        f"Basiserfassung (keine Erstbenachrichtigung): "
                        f"{offer.title}"
                    )
            elif matches:
                message = format_message(offer, test_run=notify_existing)
                if dry_run:
                    print(f"[Vorschau]\n{message}\n")
                else:
                    if token is None:
                        raise RuntimeError(
                            "TELEGRAM_BOT_TOKEN muss gesetzt sein"
                        )
                    for chat_id in chat_ids:
                        delivery_key = _delivery_state_key(offer.offer_id, chat_id)
                        if delivery_key in state and not notify_existing:
                            continue
                        previous_send = last_telegram_send.get(chat_id)
                        if previous_send is not None:
                            wait = MIN_TELEGRAM_CHAT_INTERVAL_SECONDS - (
                                time.monotonic() - previous_send
                            )
                            if wait > 0:
                                time.sleep(wait)
                        send_telegram(message, token, chat_id)
                        last_telegram_send[chat_id] = time.monotonic()
                        state[delivery_key] = datetime.now(timezone.utc).isoformat()
                        _save_state(state_path, state)
                        state_changed = False
                    print(
                        f"Benachrichtigt an {len(chat_ids)} Empfänger: {offer.title}"
                    )
            state[offer.offer_id] = datetime.now(timezone.utc).isoformat()
            if not dry_run:
                state_changed = True
        print(
            f"{source['name']}: Laufzeit "
            f"{time.monotonic() - source_started:.1f}s",
            flush=True,
        )
    if dry_run:
        print("Testlauf: Statusdatei und Telegram wurden nicht verändert.")
    else:
        state[STATE_INITIALIZED_KEY] = datetime.now(timezone.utc).isoformat()
        _save_state(state_path, state)
    return 0


def main() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument(
        "--config", type=Path, default=Path("config.json"), help="JSON-Konfiguration"
    )
    argument_parser.add_argument(
        "--state", type=Path, default=Path(os.environ.get("STATE_FILE", "state.json")),
        help="Datei für bereits gesehene Angebote",
    )
    argument_parser.add_argument(
        "--dry-run", action="store_true", help="Angebote anzeigen, nicht senden/speichern"
    )
    argument_parser.add_argument(
        "--force",
        action="store_true",
        help="Zeitfensterprüfung überspringen (für manuelle Workflow-Starts)",
    )
    argument_parser.add_argument(
        "--notify-existing",
        action="store_true",
        help="Auch bereits bekannte, passende Angebote erneut an alle Empfänger senden",
    )
    args = argument_parser.parse_args()
    try:
        return run(
            args.config,
            args.state,
            args.dry_run,
            args.force,
            args.notify_existing,
        )
    except (RuntimeError, ValueError, KeyError) as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
