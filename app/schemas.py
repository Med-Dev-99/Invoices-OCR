"""The invoice schema (from the user's prompt), the smaller Word-doc field set, and the models."""
import json
import re
from pathlib import Path

from . import config

PROMPT = (Path(__file__).parent / "invoice_prompt.txt").read_text(encoding="utf-8")
# A shorter prompt for the smaller field sets: the rules of the user's prompt that still apply,
# and the fields as one line each. Every token of it is read before each extraction.
SHORT_PROMPT = (Path(__file__).parent / "word_doc_prompt.txt").read_text(encoding="utf-8")
_SCHEMA_BLOCK = re.compile(r"```json\n(.*?)\n```", re.S)
FULL = json.loads(_SCHEMA_BLOCK.search(PROMPT).group(1))

# Fields named in "l'automatisation de l'ordonnancement des factures" for sea, air and road
# invoices, plus the totals the automatic checks need. Same keys as the full schema, so every
# result has one shape: fields left out are simply null.
ESSENTIAL_SPEC = {
    "vendor": ["name", {"registrations": ["ice"]}],
    "customer": ["name", "ice", "order_number"],
    "invoice_metadata": ["invoice_number", "invoice_date", "due_date", "invoice_type"],
    "shipment": ["transport_mode", "bl_number", "mawb", "shipment_reference", "vessel", "voyage",
                 "origin", "port_of_loading", "port_of_discharge", "place_of_delivery",
                 "destination", "departure_date", "shipper", "consignee", "container_count"],
    "containers": ["container_number", "container_type", "quantity"],
    "cargo": ["commodity", "gross_weight_kg", "chargeable_weight_kg", "volume_m3", "packages",
              "package_count"],
    "line_items": ["code", "description", "item_type", "quantity", "unit", "unit_price",
                   "currency", "exchange_rate", "amount_original", "amount_local"],
    "financial_summary": ["currency", "subtotal_ht", "total_tax", "total_ttc",
                          "total_foreign_currency", "foreign_currency_code",
                          {"exchange_rates": ["from_currency", "to_currency", "rate"]}],
}


def _names(spec) -> dict:
    if isinstance(spec, dict):
        return spec
    names = {}
    for item in spec:
        names.update({item: None} if isinstance(item, str) else item)
    return names


def subset(template, spec):
    """Keep only the keys named in spec, in the template's own order."""
    if isinstance(template, list):
        return [subset(template[0], spec)]
    names = _names(spec)
    return {key: value if names[key] is None else subset(value, names[key])
            for key, value in template.items() if key in names}


def count_fields(template) -> int:
    if isinstance(template, dict):
        return sum(count_fields(value) for value in template.values())
    if isinstance(template, list):
        return count_fields(template[0])
    return 1


FIELD_SETS = {
    "full": {"label": "Full schema (your prompt)", "template": FULL},
    "essential": {"label": "Word-doc fields", "template": subset(FULL, ESSENTIAL_SPEC)},
}
MODELS = {
    "nuextract3": {"label": "NuExtract3 4B", "tag": config.LLM_NUEXTRACT_MODEL, "style": "nuextract"},
    "qwen3.5-4b": {"label": "Qwen3.5 4B", "tag": config.LLM_QWEN_MODEL, "style": "prompt"},
}

# --- Prompt style (Qwen): the user's prompt, plus rules found necessary in testing -----------

EXTRA_RULES = """

**OUTPUT SIZE AND WORDING:**
- NEVER write a field whose value is null, empty or an empty list. Leave the key out entirely;
  missing fields are filled with null afterwards. Write compact JSON on as few lines as possible.
- Copy every line item "description" exactly as printed. Never translate or rephrase it.
- Set "code" only when the document prints a separate charge code.
- Set "quantity" and "unit_price" only when they are printed.
- "total_ttc" is the grand total in the local currency (MAD). A grand total in EUR or USD goes
  in "total_foreign_currency".
- Never copy the invoice number or B/L number into "order_number": if no order number is
  printed, it is null.
- The invoice number is printed next to the word INVOICE or FACTURE, the B/L number next to
  BL or B/L. Never swap them."""

# Repeated next to the document: small models follow the nearest instruction best.
OUTPUT_REMINDER = ("\n\nAnswer with minified JSON on ONE line, without spaces or line breaks. "
                   "Include every charge row, also rows with amount 0, and every value printed "
                   "in the document. Only leave out keys the document has no value for.")

# Without these the model, told to be brief, silently skipped amounts and order numbers.
REQUIRED = {
    "": ("vendor", "customer", "invoice_metadata", "shipment", "containers", "line_items",
         "financial_summary", "bank_details"),
    "customer": ("name", "ice", "order_number"),
    "invoice_metadata": ("invoice_number", "invoice_date", "due_date"),
    "shipment": ("bl_number", "vessel", "port_of_loading", "port_of_discharge"),
    "line_items": ("description", "item_type", "unit_price", "currency", "amount_original",
                   "amount_local"),
    "financial_summary": ("currency", "subtotal_ht", "total_tax", "total_ttc",
                          "total_foreign_currency", "exchange_rates"),
}


def json_schema(template, name=""):
    """Constrain the model to the template's keys and nesting. Core fields are mandatory."""
    if isinstance(template, dict):
        return {"type": "object", "additionalProperties": False,
                "required": [key for key in REQUIRED.get(name, ()) if key in template],
                "properties": {key: json_schema(value, key) for key, value in template.items()}}
    if isinstance(template, list):
        return {"type": "array", "items": json_schema(template[0], name)}
    return {"type": ["number", "null"] if template.startswith("Number") else ["string", "null"]}


_TYPE = re.compile(r"^(?:String|Number)(?: or null)?\.\s*")


def field_lines(template) -> str:
    """The fields under their section, one line each: path and the user's description.

    The type prefix ("String or null.") is dropped: the JSON schema sent with the request
    already holds the model to it.
    """
    lines = []

    def walk(node, path):
        if isinstance(node, list):
            walk(node[0], path + "[]")
        elif isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else key)
        else:
            meaning = _TYPE.sub("", node)
            lines.append(f"- {path}: {meaning}" if meaning else f"- {path}")

    for section, value in template.items():
        lines.append(f"{section}[]" if isinstance(value, list) else section)
        walk(value[0] if isinstance(value, list) else value, "")
    return "\n".join(lines)


def prompt_for(template) -> str:
    """The user's own prompt for the full schema; the short prompt for a smaller field set.

    Left out of the short prompt, as code or the JSON schema already handle them: JSON-only
    output, HTML entities, container number spacing, the 20-character port limit, and the
    priorities of sections the field set does not have.
    """
    if template is FULL:
        return PROMPT
    return SHORT_PROMPT.replace("{fields}", field_lines(template))


# --- NuExtract style: a typed template plus short instructions ------------------------------

ENUMS = {
    "transport_mode": ["SEA", "AIR", "ROAD", "RAIL"],
    "item_type": ["CHARGE", "TAX", "DISCOUNT"],
    "charge_category": ["FREIGHT", "LOCAL"],
}
FREE_TEXT = ("description", "name", "observations", "commodity")

NUEXTRACT_RULES = """Dates as YYYY-MM-DD. Numbers as plain JSON numbers: 2.700,00 -> 2700.00 and 27,584.55 -> 27584.55.
Never guess: use null for anything not printed. Copy amounts as printed, never recalculate.
Include every charge row. total_ttc is the grand total in MAD; a EUR or USD grand total goes in total_foreign_currency.
Container numbers without spaces. Ports at most 20 characters.
For air freight, the departure and arrival airports are port_of_loading and port_of_discharge.
The invoice number is printed next to the word INVOICE or FACTURE, the B/L number next to BL or B/L. Never swap them."""


def nuextract_template(node, key=""):
    if isinstance(node, dict):
        return {name: nuextract_template(value, name) for name, value in node.items()}
    if isinstance(node, list):
        return [nuextract_template(node[0], key)]
    if key in ENUMS:
        return ENUMS[key]
    if node.startswith("Number"):
        return "number"
    if key.endswith("_date"):
        return "date"
    return "string" if key in FREE_TEXT else "verbatim-string"
