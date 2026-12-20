#!/usr/bin/env python3
"""Poll public Austrian housing listings and notify matching new offers."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


USER_AGENT = (
    "Mozilla/5.0 (compatible; OesterreichGBVMonitor/1.0; "
    "+https://github.com/) Python-urllib"
)
REQUEST_TIMEOUT_SECONDS = 5
MIN_REQUEST_INTERVAL_SECONDS = 1.5
MAX_STATE_AGE_DAYS = 180
MAX_STATE_ENTRIES = 10_000
STATE_INITIALIZED_KEY = "__initialized__"
OFFER_LINKS = {
    "gesiba": re.compile(r"/immobilien/wohnungen/[^/?#]+", re.IGNORECASE),
    "heimbau": re.compile(r"/wohnung/[^/?#]+", re.IGNORECASE),
    "bwsg": re.compile(r"/objekt/[^/?#]+", re.IGNORECASE),
    "wiensued": re.compile(r"/object/[^/?#]+", re.IGNORECASE),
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
            r"(\d[\d.,]*)\s*(?:m²|m2|qm)(?!\w)",
            r"(?:m²|m2|qm)\s*(\d[\d.,]*)",
        ),
        text,
    )


def _extract_rooms(text: str) -> float | None:
    for pattern in (
        r"\bZimmer\s*[:=]?\s*(\d[\d.,]*)",
        r"(\d[\d.,]*)\s+Zimmer\b",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            rooms = _parse_number(match.group(1))
            if rooms is not None and 0 < rooms <= 20:
                return rooms
    return None


def _extract_cost(text: str) -> float | None:
    return _first_number(
        (
            r"€\s*(\d[\d., ]*)",
            r"(\d[\d., ]*)\s*€",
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


def _offer_card_text(anchor: _Node, source_id: str) -> str:
    anchor_text = _clean_text(anchor.text())
    if source_id == "gesiba" and anchor_text:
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


def parse_offers(source: dict[str, Any], page_url: str, page: str) -> list[Offer]:
    """Extract listing cards from a source page without executing page scripts."""
    source_id = source["id"]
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
        if not _should_include(source_id, card, cost):
            continue
        title = _title(node, card)
        area = _extract_area(card)
        rooms = _extract_rooms(card)
        location = _extract_location(card)
        identity = "|".join(
            (
                absolute_url,
                title.casefold(),
                location or "",
                str(area),
                str(rooms),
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
            )
        )
    return offers


def matches_filters(offer: Offer, filters: dict[str, Any]) -> bool:
    locations = filters.get("locations", [])
    if locations and not any(
        str(location).casefold()
        in f"{offer.location or ''} {offer.searchable_text}".casefold()
        for location in locations
    ):
        return False

    numeric_filters = (
        ("min_area_m2", offer.area_m2, lambda actual, limit: actual >= limit),
        ("max_area_m2", offer.area_m2, lambda actual, limit: actual <= limit),
        ("min_rooms", offer.rooms, lambda actual, limit: actual >= limit),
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
        if limit is not None and (actual is None or not compare(actual, float(limit))):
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


def format_message(offer: Offer) -> str:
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
        details.append(f"<b>Zimmer:</b> {offer.rooms:g}")
    if offer.monthly_cost is not None:
        german_cost = f"{offer.monthly_cost:,.2f}".replace(",", "\0")
        german_cost = german_cost.replace(".", ",").replace("\0", ".")
        details.append(f"<b>Monatliches Entgelt:</b> € {german_cost}")
    if offer.purchase_price is not None:
        german_price = f"{offer.purchase_price:,.2f}".replace(",", "\0")
        german_price = german_price.replace(".", ",").replace("\0", ".")
        details.append(f"<b>Kaufpreis:</b> € {german_price}")
    details.append(f'<a href="{html.escape(offer.url, quote=True)}">Zum Angebot</a>')
    return "\n".join(details)


def _request(
    url: str, data: bytes | None = None, error_context: str | None = None
) -> bytes:
    request = Request(
        url,
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        },
        method="POST" if data is not None else "GET",
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.read()
    except HTTPError as exc:
        raise RuntimeError(
            f"HTTP {exc.code} beim Abruf von {error_context or url}"
        ) from None
    except (URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(
            f"Netzwerkfehler bei {error_context or url}: {reason}"
        ) from None


def fetch_source(source: dict[str, Any]) -> list[Offer]:
    page = _request(source["url"])
    text = page.decode("utf-8", errors="replace")
    return parse_offers(source, source["url"], text)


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
    response = _request(endpoint, payload, error_context="Telegram API")
    try:
        result = json.loads(response)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Telegram lieferte eine ungültige API-Antwort") from exc
    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram lehnte die Nachricht ab: {result.get('description', 'unbekannter Fehler')}"
        )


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


def run(config_path: Path, state_path: Path, dry_run: bool = False) -> int:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Konfiguration {config_path} kann nicht gelesen werden: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("sources"), list):
        raise RuntimeError("Die Konfiguration muss eine Liste 'sources' enthalten")

    if not dry_run and not is_operating_time():
        print("Außerhalb des Wiener Zeitfensters (Mo-Fr, 06:00-20:59); kein Abruf.")
        return 0

    state = _load_state(state_path)
    initial_run = STATE_INITIALIZED_KEY not in state
    filters = config.get("filters", {})
    if not isinstance(filters, dict):
        raise RuntimeError("'filters' muss ein JSON-Objekt sein")

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not dry_run and (not token or not chat_id):
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN und TELEGRAM_CHAT_ID müssen als Umgebungsvariablen gesetzt sein"
        )

    last_request = 0.0
    for source in config["sources"]:
        if not source.get("enabled", True):
            print(f"Übersprungen: {source['name']} — {source.get('note', 'deaktiviert')}")
            continue
        wait = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - last_request)
        if last_request and wait > 0:
            time.sleep(wait)
        offers = fetch_source(source)
        last_request = time.monotonic()
        print(f"{source['name']}: {len(offers)} Angebote gefunden")
        for offer in offers:
            if offer.offer_id in state:
                continue
            if initial_run and not dry_run:
                print(f"Basiserfassung (keine Erstbenachrichtigung): {offer.title}")
            elif matches_filters(offer, filters):
                message = format_message(offer)
                if dry_run:
                    print(f"[Vorschau]\n{message}\n")
                else:
                    if token is None or chat_id is None:
                        raise RuntimeError(
                            "TELEGRAM_BOT_TOKEN und TELEGRAM_CHAT_ID müssen gesetzt sein"
                        )
                    send_telegram(message, token, chat_id)
                    print(f"Benachrichtigt: {offer.title}")
            state[offer.offer_id] = datetime.now(timezone.utc).isoformat()
            if not dry_run:
                _save_state(state_path, state)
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
    args = argument_parser.parse_args()
    try:
        return run(args.config, args.state, args.dry_run)
    except (RuntimeError, ValueError, KeyError) as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
