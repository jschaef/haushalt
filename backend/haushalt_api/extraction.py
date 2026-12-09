"""Reading receipts: photo or PDF in, structured receipt out.

ClaudeExtractor sends the file to the Anthropic Messages API with a JSON
schema (structured outputs), so the answer always parses. FakeExtractor
returns a fixed receipt and is used by the tests and the e2e server.
"""

import base64
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import date, time
from typing import Protocol

from PIL import Image, ImageOps

from . import config

logger = logging.getLogger("haushalt_api")

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
PDF_TYPE = "application/pdf"

# The API scales images down to about 1568 px on the long edge. A long
# receipt would become unreadable, so tall images are cut into overlapping
# tiles of at most 1:2 that are sent together in one request.
TILE_RATIO = 2.0
TILE_OVERLAP = 0.08
MAX_TILES = 8
MAX_EDGE = 1568

# Decompression bombs: a phone photo has about 12-50 megapixels.
Image.MAX_IMAGE_PIXELS = 80_000_000

_MAGIC = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"%PDF-", PDF_TYPE),
]


def sniff(data: bytes) -> str | None:
    """Media type from the file's first bytes; the client's claim is not trusted."""
    for magic, media_type in _MAGIC:
        if data.startswith(magic):
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class ExtractionError(Exception):
    pass


class ExtractionUnavailable(ExtractionError):
    """The API could not be asked (rate limit, outage): worth trying again."""


@dataclass
class ExtractedItem:
    name: str
    # paid: printed price minus discount_cents
    total_cents: int
    quantity: float = 1.0
    # piece, kg or l: what quantity counts
    unit: str = "piece"
    unit_price_cents: int | None = None
    category_key: str | None = None
    discount_cents: int = 0
    discount_label: str = ""
    # generic name to compare stores ("Vollmilch 3,5 % 1 l"), "" for deposit etc.
    compare_name: str = ""


@dataclass
class ExtractedReceipt:
    is_receipt: bool
    store_name: str = ""
    purchased_on: date | None = None
    purchased_at: time | None = None
    receipt_number: str = ""
    tse_transaction: str = ""
    tse_serial: str = ""
    branch_number: str = ""
    branch_location: str = ""
    total_cents: int = 0
    currency: str = "EUR"
    payment_method: str = ""
    items: list[ExtractedItem] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


class Extractor(Protocol):
    def extract(self, data: bytes, media_type: str, category_keys: list[str]) -> ExtractedReceipt: ...

    def read_meter(self, data: bytes, media_type: str) -> dict: ...

    def read_bill(self, data: bytes, media_type: str) -> dict: ...

    def name_products(self, names: list[str]) -> dict[str, str]: ...

    def read_branch(self, data: bytes, media_type: str) -> tuple[str, str]: ...


def _cents(value) -> int | None:
    if value is None:
        return None
    return int(round(float(value) * 100))


def _text(value, limit: int) -> str:
    """A printed number or code; whitespace collapsed, "" when missing."""
    return " ".join(str(value).split())[:limit] if value is not None else ""


def _time(value) -> time | None:
    if not value:
        return None
    try:
        return time.fromisoformat(str(value).strip())
    except ValueError:
        return None


UNITS = ("piece", "kg", "l")


def _item(item: dict) -> ExtractedItem:
    printed = _cents(item.get("total")) or 0
    # the discount belongs to this article: what was paid is the price minus it
    discount = abs(_cents(item.get("discount")) or 0)
    return ExtractedItem(
        name=str(item.get("name", "")).strip()[:256] or "?",
        total_cents=printed - discount,
        quantity=float(item.get("quantity") or 1),
        unit=item.get("unit") if item.get("unit") in UNITS else "piece",
        unit_price_cents=_cents(item.get("unit_price")),
        category_key=item.get("category"),
        discount_cents=discount,
        discount_label=_text(item.get("discount_label"), 64) if discount else "",
        compare_name=_text(item.get("compare_name"), 128),
    )


def parse_result(raw: dict) -> ExtractedReceipt:
    """Turn the model's JSON (amounts in currency units) into cents. Values
    that are not printed (time, TSE, receipt number) stay empty."""
    purchased_on = None
    if raw.get("purchased_on"):
        try:
            purchased_on = date.fromisoformat(raw["purchased_on"])
        except ValueError:
            purchased_on = None
    items = [_item(item) for item in raw.get("items") or [] if isinstance(item, dict)]
    total = _cents(raw.get("total"))
    if total is None:
        total = sum(item.total_cents for item in items)
    return ExtractedReceipt(
        is_receipt=bool(raw.get("is_receipt", True)),
        store_name=str(raw.get("store_name") or "").strip()[:128],
        purchased_on=purchased_on,
        purchased_at=_time(raw.get("purchased_time")),
        receipt_number=_text(raw.get("receipt_number"), 32),
        tse_transaction=_text(raw.get("tse_transaction"), 64),
        tse_serial=_text(raw.get("tse_serial"), 128),
        branch_number=_text(raw.get("branch_number"), 32),
        branch_location=_text(raw.get("branch_location"), 64),
        total_cents=total,
        currency=(raw.get("currency") or "EUR").upper()[:3],
        payment_method=str(raw.get("payment_method") or "")[:32],
        items=items,
        raw=raw,
    )


def receipt_schema(category_keys: list[str]) -> dict:
    nullable_number = {"type": ["number", "null"]}
    nullable_text = {"type": ["string", "null"]}
    return {
        "type": "object",
        "properties": {
            "is_receipt": {"type": "boolean"},
            "store_name": {"type": "string"},
            "purchased_on": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "purchased_time": {"type": ["string", "null"], "description": "HH:MM"},
            "receipt_number": nullable_text,
            "tse_transaction": nullable_text,
            "tse_serial": nullable_text,
            "branch_number": nullable_text,
            "branch_location": nullable_text,
            "currency": {"type": "string"},
            "total": nullable_number,
            "payment_method": {"type": "string", "enum": ["cash", "card", "other", "unknown"]},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "quantity": {"type": "number"},
                        "unit": {"type": "string", "enum": list(UNITS)},
                        "unit_price": nullable_number,
                        "total": {"type": "number"},
                        "discount": nullable_number,
                        "discount_label": nullable_text,
                        "category": {"type": "string", "enum": category_keys},
                        "compare_name": {"type": "string"},
                    },
                    "required": [
                        "name", "quantity", "unit", "unit_price", "total", "discount", "discount_label", "category", "compare_name",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": [
            "is_receipt", "store_name", "purchased_on", "purchased_time", "receipt_number", "tse_transaction",
            "tse_serial", "branch_number", "branch_location", "currency", "total", "payment_method", "items",
        ],
        "additionalProperties": False,
    }


# shared by the receipt prompt and the naming of older lines (name_products)
COMPARE_RULE = """compare_name: a generic German product name so the same product can be compared
across shops, whatever the chain or brand: drop brand and store-brand names ("JA!",
"Milbona", "gut&günstig", "K-Classic"), keep what makes it the same product (kind,
fat content, variety, organic "Bio") and the pack size written as number, space, unit
("1 l", "500 g", "6 x 1,5 l", "10 Stück"). Examples: "JA! Frische Vollmilch 3,5% 1L" ->
"Vollmilch 3,5 % 1 l"; "Milbona Frische Milch 3,5% 1l" -> "Vollmilch 3,5 % 1 l"; "BIO
BANANEN" (weighed) -> "Bio Bananen"; "Spuelmittel Pril 500ml" -> "Spülmittel 500 ml".
Weighed goods have no pack size. Use an empty string for deposit, discounts, bags and
anything that is not a product."""


# shared by the receipt prompt and the reading of older receipts (read_branch)
BRANCH_RULE = """branch_number: the number of the store's branch as printed ("Filiale 1234",
"Fil.-Nr. 1234", "Markt 0815"), only the number; null if not printed. Not a register,
receipt or tax number. branch_location: the town of the branch from its printed
address, with the district only when it is printed ("Bonn-Beuel", "Köln"), without
street and postcode; null if no address is printed. Never invent
them, and never take them from the chain's head office address."""

BRANCH_SCHEMA = {
    "type": "object",
    "properties": {"branch_number": {"type": ["string", "null"]}, "branch_location": {"type": ["string", "null"]}},
    "required": ["branch_number", "branch_location"],
    "additionalProperties": False,
}

PROMPT = """Read this shopping receipt (usually German) and return its content as JSON.

- store_name: the shop or chain as a person would name it (e.g. "REWE", "Aldi Süd", "dm").
- purchased_on: purchase date as YYYY-MM-DD, null if not printed.
- purchased_time: time of the purchase as HH:MM (24 h), null if not printed. With a TSE
  block prefer its start time.
- receipt_number: the store's receipt number ("Bon-Nr.", "Beleg-Nr."), null if not printed.
- tse_transaction: the TSE transaction number ("TSE-Transaktion", "Transaktionsnummer",
  "TA-Nr."), tse_serial: the TSE serial number ("TSE-Seriennummer", "Kassen-Serien-Nr."),
  each exactly as printed, null if not printed. Never invent them.
- branch_number, branch_location: see the branch rule at the end.
- items: one entry per article line in receipt order. Use the article text as printed,
  expanded only where an abbreviation is obvious. quantity and unit_price come from lines
  like "2 x 1,29"; total is the line amount as printed.
- unit: what quantity counts. Weighed or measured goods ("0,532 kg x 2,99 EUR/kg")
  use the weight in kg or the volume in l as quantity (grams and ml converted: 500 g ->
  0.5 kg); everything else is piece with the number of pieces (also packs like
  "Milch 1L", which is one piece).
- A discount printed directly under an article for that article ("Preisvorteil",
  "Rabatt", "Aktion", "Coupon" with the article's price reduced) is not an item of its own:
  put its amount as a positive number into that article's discount and its text into
  discount_label; total stays the printed price. Otherwise discount and discount_label
  are null.
- Discounts on the whole purchase (a percentage on everything, a receipt coupon) and
  returned deposit (Pfand, Leergut) are their own items with a negative total. Do not list
  subtotals, tax lines, payment lines or change.
- total: the amount paid. The item totals minus their discounts should add up to it.
- category: the best fitting key; deposit lines use "deposit" if that key exists.
- compare_name: see below.
- Amounts are plain numbers in the receipt currency (1,29 € -> 1.29).
- If the image is not a receipt or invoice, set is_receipt to false and leave items empty.

""" + BRANCH_RULE + "\n\n" + COMPARE_RULE


def _encode_jpeg(image: Image.Image) -> str:
    if max(image.size) > MAX_EDGE:
        image = image.copy()
        image.thumbnail((MAX_EDGE, MAX_EDGE))
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=88)
    return base64.standard_b64encode(buffer.getvalue()).decode()


def image_tiles(data: bytes) -> list[str]:
    """base64 JPEG tiles of an image, top to bottom."""
    try:
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    except Image.DecompressionBombError as exc:
        raise ExtractionError("Image too large") from exc
    except Exception as exc:  # Pillow raises many types for broken files
        raise ExtractionError(f"Unreadable image: {exc}") from exc
    width, height = image.size
    tile_height = int(width * TILE_RATIO)
    if height <= tile_height * 1.15:
        return [_encode_jpeg(image)]
    step = int(tile_height * (1 - TILE_OVERLAP))
    count = min(MAX_TILES, -(-(height - tile_height) // step) + 1)
    if count == MAX_TILES:  # very long receipt: stretch the tiles instead
        tile_height = int(height / (MAX_TILES * (1 - TILE_OVERLAP) + TILE_OVERLAP))
        step = int(tile_height * (1 - TILE_OVERLAP))
    tiles = []
    for index in range(count):
        top = min(index * step, height - tile_height)
        tiles.append(_encode_jpeg(image.crop((0, top, width, top + tile_height))))
    return tiles


def content_blocks(data: bytes, media_type: str) -> list[dict]:
    if media_type == PDF_TYPE:
        encoded = base64.standard_b64encode(data).decode()
        return [{"type": "document", "source": {"type": "base64", "media_type": PDF_TYPE, "data": encoded}}]
    if media_type in IMAGE_TYPES:
        tiles = image_tiles(data)
        blocks: list[dict] = []
        if len(tiles) > 1:
            blocks.append({"type": "text", "text": f"The image is split into {len(tiles)} overlapping parts, top to bottom."})
        for tile in tiles:
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": tile}})
        return blocks
    raise ExtractionError(f"Unsupported file type {media_type}")


class ClaudeExtractor:
    def __init__(self, client=None, model: str | None = None, effort: str | None = None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = client
        self.model = model or config.RECEIPT_MODEL
        self.effort = effort or config.RECEIPT_EFFORT
        # tokens of the latest request (input, output), for the model comparison
        self.last_usage: tuple[int, int] | None = None

    def _ask(self, data: bytes, media_type: str, prompt: str, schema: dict, what: str) -> dict:
        """One structured-output request about one file; the parsed JSON answer."""
        return self._request(content_blocks(data, media_type) + [{"type": "text", "text": prompt}], schema, what)

    def _request(self, content: list[dict], schema: dict, what: str) -> dict:
        import anthropic

        # fallbacks="default": if a safety classifier declines, the API
        # retries on a fallback model inside the same call. Haiku models have
        # no server-side fallback, so they go without it.
        fallback = {} if self.model.startswith("claude-haiku") else {
            "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default",
        }
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
                messages=[{"role": "user", "content": content}],
                **fallback,
            )
        except anthropic.RateLimitError as exc:
            raise ExtractionUnavailable("Rate limited by the Anthropic API, try again later") from exc
        except anthropic.APIStatusError as exc:
            raise ExtractionUnavailable(f"Anthropic API error {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise ExtractionUnavailable("Anthropic API not reachable") from exc
        if response.stop_reason == "refusal":
            raise ExtractionError("The model declined to read this file")
        if response.stop_reason == "max_tokens":
            raise ExtractionError("File too long for one answer")
        text = next((block.text for block in response.content if block.type == "text"), None)
        if text is None:
            raise ExtractionError("Empty answer from the model")
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ExtractionError("Answer was not valid JSON") from exc
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.last_usage = (usage.input_tokens, usage.output_tokens)
            logger.info("%s read: %s input / %s output tokens", what, usage.input_tokens, usage.output_tokens)
        return raw

    def extract(self, data: bytes, media_type: str, category_keys: list[str]) -> ExtractedReceipt:
        return parse_result(self._ask(data, media_type, PROMPT, receipt_schema(category_keys), "receipt"))

    def read_meter(self, data: bytes, media_type: str) -> dict:
        return parse_meter(self._ask(data, media_type, METER_PROMPT, METER_SCHEMA, "meter"))

    def read_bill(self, data: bytes, media_type: str) -> dict:
        return parse_bill(self._ask(data, media_type, BILL_PROMPT, BILL_SCHEMA, "bill"))

    def name_products(self, names: list[str]) -> dict[str, str]:
        """Comparison names for article texts of older receipts, text only."""
        listing = "\n".join(f"{index}: {name}" for index, name in enumerate(names))
        prompt = f"{NAMES_PROMPT}\n\n{COMPARE_RULE}\n\nArticle texts:\n{listing}"
        raw = self._request([{"type": "text", "text": prompt}], NAMES_SCHEMA, "names")
        return parse_names(raw, names)

    def read_branch(self, data: bytes, media_type: str) -> tuple[str, str]:
        """Branch number and location of an older receipt, nothing else."""
        prompt = "This is a shopping receipt, usually German. Return only its store branch as JSON.\n\n" + BRANCH_RULE
        return parse_branch(self._ask(data, media_type, prompt, BRANCH_SCHEMA, "branch"))


NAMES_PROMPT = """These are article texts from German shopping receipts, one per line with
its number. Give each one a comparison name by the rule below. Answer for every number."""

NAMES_SCHEMA = {
    "type": "object",
    "properties": {
        "names": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"index": {"type": "integer"}, "compare_name": {"type": "string"}},
                "required": ["index", "compare_name"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["names"],
    "additionalProperties": False,
}


def parse_names(raw: dict, names: list[str]) -> dict[str, str]:
    """{article text: comparison name}; numbers the model made up are ignored."""
    out = {}
    for entry in raw.get("names") or []:
        if not isinstance(entry, dict):
            continue
        index = entry.get("index")
        if isinstance(index, int) and 0 <= index < len(names):
            out[names[index]] = _text(entry.get("compare_name"), 128)
    return out


FAKE_RECEIPT = {
    "is_receipt": True,
    "store_name": "REWE",
    "purchased_on": None,  # today, filled in by FakeExtractor
    "purchased_time": "18:05",
    "receipt_number": "4711",
    "tse_transaction": None,  # from FAKE_TSE in the file, see FakeExtractor
    "tse_serial": None,
    "branch_number": "1234",
    "branch_location": "Köln-Ehrenfeld",
    "currency": "EUR",
    "total": 12.43,
    "payment_method": "card",
    "items": [
        {"name": "JA! Frischmilch 3,5% 1L", "quantity": 2, "unit": "piece", "unit_price": 1.09, "total": 2.18, "category": "groceries",
         "compare_name": "Vollmilch 3,5 % 1 l"},
        {"name": "Bio Bananen", "quantity": 1.15, "unit": "kg", "unit_price": 1.99, "total": 2.29, "discount": 0.30,
         "discount_label": "Preisvorteil", "category": "groceries", "compare_name": "Bio Bananen"},
        {"name": "Mineralwasser 6x1,5L", "quantity": 1, "unit": "piece", "unit_price": None, "total": 3.54, "category": "drinks",
         "compare_name": "Mineralwasser 6 x 1,5 l"},
        {"name": "Pfand", "quantity": 1, "unit": "piece", "unit_price": None, "total": 1.50, "category": "deposit", "compare_name": ""},
        {"name": "Spülmittel", "quantity": 1, "unit": "piece", "unit_price": None, "total": 3.22, "category": "household",
         "compare_name": "Spülmittel"},
    ],
}


def parse_branch(raw: dict) -> tuple[str, str]:
    return _text(raw.get("branch_number"), 32), _text(raw.get("branch_location"), 64)


FAKE_TSE = b"fake-tse:"
FAKE_BRANDS = {"ja!", "milbona", "k-classic"}


class FakeExtractor:
    @staticmethod
    def _check(media_type: str) -> None:
        if media_type not in IMAGE_TYPES | {PDF_TYPE}:
            raise ExtractionError(f"Unsupported file type {media_type}")

    def read_meter(self, data: bytes, media_type: str) -> dict:
        self._check(media_type)
        return parse_meter(FAKE_METER)

    def read_bill(self, data: bytes, media_type: str) -> dict:
        self._check(media_type)
        return parse_bill(FAKE_BILL)

    def read_branch(self, data: bytes, media_type: str) -> tuple[str, str]:
        self._check(media_type)
        return parse_branch(FAKE_RECEIPT)

    def name_products(self, names: list[str]) -> dict[str, str]:
        """Drops the brand words tests use; "Pfand" is no product."""
        out = {}
        for name in names:
            words = [w for w in name.split() if w.lower() not in FAKE_BRANDS]
            out[name] = "" if name.lower().startswith("pfand") else " ".join(words)
        return out

    def extract(self, data: bytes, media_type: str, category_keys: list[str]) -> ExtractedReceipt:
        if media_type not in IMAGE_TYPES | {PDF_TYPE}:
            raise ExtractionError(f"Unsupported file type {media_type}")
        raw = json.loads(json.dumps(FAKE_RECEIPT))
        raw["purchased_on"] = date.today().isoformat()
        # tests mark a "printed" TSE transaction with bytes after the image
        marker = data.rfind(FAKE_TSE)
        if marker >= 0:
            raw["tse_transaction"] = (data[marker + len(FAKE_TSE):].split() or [b""])[0].decode(errors="replace")
            raw["tse_serial"] = "fake-tse-serial"
        return parse_result(raw)


# --- utility meters and bills ---------------------------------------------

UTILITY_KINDS = ["electricity", "gas", "water", "heat", "other"]

METER_PROMPT = """This photo shows a utility meter (electricity, gas, water or heat), usually German.
Return the reading as JSON.
- value: the number on the main register as a decimal number. Digits after the decimal
  separator are often red or in a red frame; include them as decimals. Ignore other
  numbers (meter number, year of calibration, constants like "imp/kWh").
- unit: the unit printed next to the register (kWh, m3, MWh, ...).
- meter_number: the serial number printed on the meter (often "Nr." or a barcode
  number), empty string if not readable.
- kind: electricity for kWh meters, gas for gas meters (m3, often "Gas" or "G4"), water
  for water meters (m3), heat for heat meters.
- If the photo is not a meter or the register is not readable, set is_meter to false."""

METER_SCHEMA = {
    "type": "object",
    "properties": {
        "is_meter": {"type": "boolean"},
        "kind": {"type": "string", "enum": UTILITY_KINDS},
        "value": {"type": ["number", "null"]},
        "unit": {"type": "string"},
        "meter_number": {"type": "string"},
    },
    "required": ["is_meter", "kind", "value", "unit", "meter_number"],
    "additionalProperties": False,
}

BILL_PROMPT = """This is an annual utility bill (Jahresabrechnung) for electricity, gas, water
or heat, usually German. Return its key figures as JSON. Amounts are gross (incl. VAT),
plain numbers in EUR.
- period_start, period_end: billing period as YYYY-MM-DD.
- consumption and unit: total consumption in the period (kWh or m3).
- total_cost: gross total for the period.
- paid: sum of instalments (Abschlaege) paid in the period.
- balance: paid minus total_cost (positive = credit/Guthaben, negative = Nachzahlung).
- unit_price_ct: gross energy/working price in cent per unit (Arbeitspreis), null if not stated.
- base_fee_monthly: gross base fee per month (Grundpreis), null if not stated.
- new_instalment: the new monthly instalment from now on, null if not stated.
- meter_number: the meter number on the bill, empty string if none.
- provider: the supplier's name.
If the document is not a utility bill, set is_bill to false."""

BILL_SCHEMA = {
    "type": "object",
    "properties": {
        "is_bill": {"type": "boolean"},
        "kind": {"type": "string", "enum": UTILITY_KINDS},
        "provider": {"type": "string"},
        "meter_number": {"type": "string"},
        "period_start": {"type": ["string", "null"]},
        "period_end": {"type": ["string", "null"]},
        "consumption": {"type": ["number", "null"]},
        "unit": {"type": "string"},
        "total_cost": {"type": ["number", "null"]},
        "paid": {"type": ["number", "null"]},
        "balance": {"type": ["number", "null"]},
        "unit_price_ct": {"type": ["number", "null"]},
        "base_fee_monthly": {"type": ["number", "null"]},
        "new_instalment": {"type": ["number", "null"]},
    },
    "required": [
        "is_bill", "kind", "provider", "meter_number", "period_start", "period_end", "consumption", "unit",
        "total_cost", "paid", "balance", "unit_price_ct", "base_fee_monthly", "new_instalment",
    ],
    "additionalProperties": False,
}


def _iso(value) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _unit(text: str) -> str:
    value = (text or "").strip().replace("³", "3").replace(" ", "")
    return {"m3": "m³", "kwh": "kWh", "mwh": "MWh"}.get(value.lower(), value[:16])


def parse_meter(raw: dict) -> dict:
    value = raw.get("value")
    return {
        "is_meter": bool(raw.get("is_meter")) and value is not None,
        "kind": raw.get("kind") if raw.get("kind") in UTILITY_KINDS else "other",
        "value": float(value) if value is not None else None,
        "unit": _unit(raw.get("unit", "")),
        "meter_number": str(raw.get("meter_number") or "").strip()[:64],
    }


def parse_bill(raw: dict) -> dict:
    total = _cents(raw.get("total_cost"))
    paid = _cents(raw.get("paid"))
    balance = _cents(raw.get("balance"))
    if balance is None and total is not None and paid is not None:
        balance = paid - total
    return {
        "is_bill": bool(raw.get("is_bill")),
        "kind": raw.get("kind") if raw.get("kind") in UTILITY_KINDS else "other",
        "provider": str(raw.get("provider") or "").strip()[:128],
        "meter_number": str(raw.get("meter_number") or "").strip()[:64],
        "period_start": _iso(raw.get("period_start")),
        "period_end": _iso(raw.get("period_end")),
        "consumption": float(raw["consumption"]) if raw.get("consumption") is not None else None,
        "unit": _unit(raw.get("unit", "")),
        "total_cents": total,
        "paid_cents": paid,
        "balance_cents": balance,
        "unit_price_ct": float(raw["unit_price_ct"]) if raw.get("unit_price_ct") is not None else None,
        "base_fee_monthly_cents": _cents(raw.get("base_fee_monthly")),
        "new_instalment_cents": _cents(raw.get("new_instalment")),
    }


FAKE_METER = {"is_meter": True, "kind": "electricity", "value": 12345.6, "unit": "kWh", "meter_number": "1ESY1160123456"}

FAKE_BILL = {
    "is_bill": True, "kind": "electricity", "provider": "Stadtwerke Beispiel", "meter_number": "1ESY1160123456",
    "period_start": "2025-01-01", "period_end": "2025-12-31", "consumption": 2400, "unit": "kWh",
    "total_cost": 960.0, "paid": 900.0, "balance": -60.0, "unit_price_ct": 32.5, "base_fee_monthly": 15.0,
    "new_instalment": 85.0,
}


_extractor: Extractor | None = None


def get_extractor() -> Extractor:
    global _extractor
    if _extractor is None:
        _extractor = FakeExtractor() if config.EXTRACTOR == "fake" else ClaudeExtractor()
    return _extractor
