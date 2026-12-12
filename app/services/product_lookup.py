"""Look up a barcode (EAN) at Open Food Facts: product name and package size.

Only the server asks (never the family's browsers), only this fixed host, with a short timeout and a
size limit. Results are cached for a day; if the service can't be reached the user just types the name.
"""

import logging
import re
import threading
import time
from dataclasses import dataclass

import httpx

from app.recipe_sources.base import USER_AGENT

log = logging.getLogger("mampfplan.products")

API = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
FIELDS = "product_name,product_name_de,generic_name,generic_name_de,brands,quantity,categories"
TIMEOUT = httpx.Timeout(6.0, connect=4.0)
MAX_BYTES = 512 * 1024
CACHE_SECONDS = 24 * 3600
MISS_SECONDS = 600

_QUANTITY = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|g|mg|l|cl|dl|ml)\b", re.IGNORECASE)
_TO_G_OR_ML = {"mg": 0.001, "g": 1.0, "kg": 1000.0, "ml": 1.0, "cl": 10.0, "dl": 100.0, "l": 1000.0}


@dataclass(frozen=True)
class Product:
    ean: str
    name: str
    brand: str = ""
    quantity: str = ""  # as printed, e.g. „400 g“
    unit_weight: float | None = None  # g or ml per piece
    categories: str = ""


def parse_quantity(text: str) -> float | None:
    """„400 g“ → 400, „1,5 l“ → 1500, „6 x 0,5 l“ → 500 (per piece)."""
    matches = _QUANTITY.findall(text or "")
    if not matches:
        return None
    value, unit = matches[-1]
    return round(float(value.replace(",", ".")) * _TO_G_OR_ML[unit.lower()], 3)


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}, follow_redirects=False)


MAX_CACHE = 2000
_cache: dict[str, tuple[float, Product | None]] = {}
_lock = threading.Lock()


def lookup(ean: str, client: httpx.Client | None = None) -> Product | None:
    now = time.monotonic()
    with _lock:
        hit = _cache.get(ean)
    if hit and now < hit[0]:
        return hit[1]
    try:
        product = _fetch(ean, client)
    except _Unreachable:
        return None  # not cached: next scan tries again
    with _lock:
        if len(_cache) > MAX_CACHE:
            _cache.clear()
        _cache[ean] = (now + (CACHE_SECONDS if product else MISS_SECONDS), product)
    return product


def clear_cache() -> None:
    with _lock:
        _cache.clear()


class _Unreachable(Exception):
    pass


def _fetch(ean: str, client: httpx.Client | None) -> Product | None:
    own = client is None
    client = client or _client()
    try:
        response = client.get(API.format(code=ean), params={"fields": FIELDS})
        if response.status_code == 404:
            return None
        if response.status_code != 200 or len(response.content) > MAX_BYTES:
            raise _Unreachable
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.info("Produkt %s nicht nachgeschlagen: %s", ean, type(exc).__name__)
        raise _Unreachable from exc
    finally:
        if own:
            client.close()
    if not isinstance(data, dict) or data.get("status") != 1 or not isinstance(data.get("product"), dict):
        return None
    p = data["product"]

    def text(key: str) -> str:
        value = p.get(key)
        return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""

    name = text("product_name_de") or text("product_name") or text("generic_name_de") or text("generic_name")
    if not name:
        return None
    quantity = text("quantity")[:40]
    return Product(
        ean=ean,
        name=name[:100],
        brand=text("brands").split(",")[0].strip()[:60],
        quantity=quantity,
        unit_weight=parse_quantity(quantity),
        categories=text("categories")[:300],
    )
