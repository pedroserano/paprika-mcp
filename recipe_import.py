"""Read a recipe from a web page's schema.org Recipe data (JSON-LD), so it can be
saved to Paprika. Pages without that markup can't be read."""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

MAX_BYTES = 3_000_000


class RecipeImportError(Exception):
    pass


def check_url(url: str) -> str:
    """Only public http(s) addresses. Refusing private and loopback addresses
    keeps the connector from being used to probe the user's own network. (A
    redirect to a private address isn't caught here.)"""
    url = (url or "").strip()
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise RecipeImportError("Give a full http or https link.")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise RecipeImportError(f"Couldn't find the host {p.hostname}.") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise RecipeImportError("That link points to a private address, so I won't fetch it.")
    return url


def fetch_page(url: str) -> str:
    url = check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "paprika-mcp recipe import",
                                               "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(MAX_BYTES + 1)
            charset = resp.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as e:  # must come before URLError (its parent)
        raise RecipeImportError(f"The page returned HTTP {e.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RecipeImportError(f"Couldn't load the page: {getattr(e, 'reason', e)}") from None
    if len(raw) > MAX_BYTES:
        raise RecipeImportError("The page is too large to read.")
    return raw.decode(charset, errors="replace")


class _JSONLD(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks: list[str] = []
        self._in = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json":
            self._in, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self._in = False
            self.blocks.append("".join(self._buf))

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def find_recipe_node(page: str) -> dict:
    parser = _JSONLD()
    parser.feed(page)
    for block in parser.blocks:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        for node in _walk(data):
            types = node.get("@type")
            if "Recipe" in (types if isinstance(types, list) else [types]):
                return node
    raise RecipeImportError("No recipe data found on that page (no schema.org Recipe markup).")


def clean(text) -> str:
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"[ \t]+", " ", html.unescape(text)).strip()


def _text(v) -> str:
    if isinstance(v, list):
        v = next((x for x in v if x), "")
    if isinstance(v, dict):
        v = v.get("name") or v.get("@value") or ""
    return clean(v)


def _image(v) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    if isinstance(v, dict):
        v = v.get("url") or ""
    return str(v or "").strip()


def _ingredients(v) -> list[str]:
    items = v if isinstance(v, list) else [v]
    return [clean(x) for x in items if clean(x)]


def _steps(v) -> list[str]:
    out: list[str] = []

    def add(x):
        if isinstance(x, str):
            out.append(x)
        elif isinstance(x, list):
            for y in x:
                add(y)
        elif isinstance(x, dict):
            if "itemListElement" in x:  # HowToSection
                add(x["itemListElement"])
            else:  # HowToStep
                out.append(x.get("text") or x.get("name") or "")

    add(v)
    return [s for s in (clean(s) for s in out) if s]


_ISO = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def duration_text(iso) -> str:
    """'PT1H30M' -> '1 hr 30 min'. Empty when missing or unreadable."""
    m = _ISO.match(str(iso or "").strip().upper())
    if not m:
        return ""
    days, hours, mins = (int(x) if x else 0 for x in m.groups())
    hours += days * 24
    parts = []
    if hours:
        parts.append(f"{hours} hr")
    if mins:
        parts.append(f"{mins} min")
    return " ".join(parts)


def recipe_from_node(node: dict, url: str) -> dict:
    ingredients = _ingredients(node.get("recipeIngredient") or node.get("ingredients"))
    directions = _steps(node.get("recipeInstructions"))
    if not ingredients and not directions:
        raise RecipeImportError("The recipe data on that page is empty.")
    yield_ = node.get("recipeYield")
    if isinstance(yield_, list):
        yield_ = yield_[0] if yield_ else ""
    source = _text(node.get("publisher")) or _text(node.get("author")) \
        or urllib.parse.urlparse(url).hostname or ""
    return {
        "name": _text(node.get("name")) or url,
        "ingredients": "\n".join(ingredients),
        "directions": "\n\n".join(directions),
        "description": _text(node.get("description")),
        "servings": clean(yield_),
        "prep_time": duration_text(node.get("prepTime")),
        "cook_time": duration_text(node.get("cookTime")),
        "total_time": duration_text(node.get("totalTime")),
        "source": source,
        "source_url": url,
        "image_url": _image(node.get("image")),
    }


def recipe_from_url(url: str) -> dict:
    url = check_url(url)
    return recipe_from_node(find_recipe_node(fetch_page(url)), url)
