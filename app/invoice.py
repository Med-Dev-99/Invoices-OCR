"""Fill the unified invoice JSON from OCR text with a local language model, then check it."""
import html
import json
import re
import unicodedata
from datetime import date

from . import config, schemas

TEMPLATE = schemas.FULL
PORT_FIELDS = ("port_of_loading", "port_of_discharge", "place_of_delivery", "destination")
CHARS_PER_TOKEN = 2.8  # cautious: French invoices are full of numbers and short words


class ExtractionFailed(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# --- Document text ----------------------------------------------------------------------

_CELL = re.compile(r"\S+(?: \S+)*")  # cells on a line are separated by two spaces or more
_QUANTITY = re.compile(r"^\d[\d.,]*\s?[^\W\d_]{1,4}$")  # "4 PLT", "1682.00 KG"


def _cells(line: str) -> list[tuple[int, int, str]]:
    return [(match.start(), match.end(), match.group()) for match in _CELL.finditer(line)]


def _is_label(cell: str) -> bool:
    """A column label: words, with a colon only at the end and no reference number in it."""
    letters = sum(char.isalpha() for char in cell)
    return (cell[0].isalpha() and letters >= 2 and letters > sum(char.isdigit() for char in cell)
            and ":" not in cell[:-1] and not re.search(r"\d{3}", cell) and len(cell) <= 40)


def _is_code(cell: str) -> bool:
    """A number, an amount with its unit, or a reference such as ABC1234567 or 40RH."""
    digits = sum(char.isdigit() for char in cell)
    return digits >= sum(char.isalpha() for char in cell) or bool(_QUANTITY.match(cell))


def _gap(a: tuple, b: tuple) -> int:
    return max(a[0] - b[1], b[0] - a[1], 0)


def _owners(labels: list[tuple], values: list[tuple]) -> list[int] | None:
    """Which label each value sits under, or None when that is not clear."""
    owners = []
    for value in values:
        gaps = sorted((_gap(label, value), index) for index, label in enumerate(labels))
        if len(gaps) > 1 and gaps[0][0] * 2 >= gaps[1][0]:
            return None  # about as close to two labels
        owners.append(gaps[0][1])
    if owners != sorted(set(owners)):
        return None  # two values under one label, or crossed columns
    return owners


def _value_row(line: str, labels: list[tuple]) -> tuple[list[tuple], list[str]] | None:
    """The values on a line under a row of labels, and the cells that carry their own label.

    Every value has a digit and at least one is a code or an amount, so the second line
    of an address ("1 AVENUE PASTEUR") does not count.
    """
    values, labelled = [], []
    for cell in _cells(line):
        if ":" in cell[2]:
            labelled.append(cell[2])  # kept as it is, after the pairs
        elif any(char.isdigit() for char in cell[2]) and len(cell[2]) <= 40 and not labelled:
            values.append(cell)
        else:
            return None
    if values and len(values) <= len(labels) and any(_is_code(cell[2]) for cell in values):
        return values, labelled
    return None


def pair_header_rows(text: str) -> str:
    """Join column labels to the values printed under them.

    Some invoices print a row of labels ("BL No:    INVOICE") with the values on the next
    row. The models then pair them in the wrong order, so such a pair of rows becomes one
    line, "BL No: ABC1234567    INVOICE: XYZ7654321". Tables are left alone: a row of
    labels counts only when exactly one row of values follows it.
    """
    lines, out, index = text.splitlines(), [], 0
    while index < len(lines):
        line = lines[index]
        labels = _cells(line)
        below = None
        if len(labels) >= 2 and all(_is_label(cell[2]) for cell in labels) and index + 1 < len(lines):
            below = _value_row(lines[index + 1], labels)
            if below and index + 2 < len(lines):
                after = _value_row(lines[index + 2], labels)
                if after and not after[1]:
                    below = None  # a table with several rows
        owners = _owners(labels, below[0]) if below else None
        if owners is None:
            out.append(line)
            index += 1
            continue
        given = dict(zip(owners, (cell[2] for cell in below[0]), strict=True))
        parts = []
        for number, (_, _, label) in enumerate(labels):
            if number in given:
                label = f"{label if label.endswith(':') else label + ':'} {given[number]}"
            parts.append(label)
        out.append(" " * labels[0][0] + "    ".join(parts + below[1]))
        index += 2
    return "\n".join(out)


def _clean_page(text: str) -> str:
    # Keep the layout spacing: it is what tells which value sits under which label.
    text = "\n".join(line.rstrip() for line in text.splitlines())
    text = pair_header_rows(text)
    text = re.sub(r" {40,}", " " * 40, text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _is_conditions_page(text: str) -> bool:
    digits = sum(char.isdigit() for char in text) / max(len(text), 1)
    return len(text) > 4000 and digits < 0.03 and "condition" in text.lower()


def document_text(result: dict, max_chars: int | None = None) -> tuple[str, list[str]]:
    """Text of each page for the model, and notes about anything left out."""
    notes, pages, skipped = [], [], []
    for page in result["pages"]:
        text = _clean_page(page["text"])
        if _is_conditions_page(text):
            skipped.append(page["page"])
        elif text:
            pages.append((page["page"], f"--- PAGE {page['page']} ---\n{text}"))
    if skipped:
        notes.append(f"Page(s) {', '.join(map(str, skipped))} look like general conditions "
                     "and were not sent to the model.")
    if max_chars is not None:
        kept, size = [], 0
        for index, (number, text) in enumerate(pages):
            if size + len(text) > max_chars:
                if not kept:
                    kept.append((number, text[:max_chars]))
                    notes.append(f"Page {number} was cut: the document is too long for the model.")
                    index += 1
                left = [str(n) for n, _ in pages[index:]]
                if left:
                    notes.append(f"Page(s) {', '.join(left)} were not sent to the model: "
                                 "the document is too long.")
                break
            kept.append((number, text))
            size += len(text) + 2
        pages = kept
    return "\n\n".join(text for _, text in pages), notes


# --- Request and answer -----------------------------------------------------------------

def build_request(ocr_result: dict, model_key: str, fields_key: str) -> tuple[dict, str, list[str]]:
    model = schemas.MODELS[model_key]
    template = schemas.FIELD_SETS[fields_key]["template"]
    if model["style"] == "nuextract":
        template_text = json.dumps(schemas.nuextract_template(template), indent=1)
        fixed = len(template_text) + len(schemas.NUEXTRACT_RULES)
    else:
        system = schemas.prompt_for(template) + schemas.EXTRA_RULES
        fixed = len(system) + len(schemas.OUTPUT_REMINDER)
    budget = int((config.LLM_CONTEXT - config.LLM_MAX_OUTPUT - fixed / 3.5 - 200) * CHARS_PER_TOKEN)
    text, notes = document_text(ocr_result, max(budget, 2000))

    body = {
        "model": model["tag"],
        "think": False,
        "keep_alive": config.LLM_KEEP_ALIVE,
        # num_gpu 0 keeps inference on the CPU even if the server can see a GPU.
        "options": {"temperature": 0, "num_gpu": 0, "num_thread": config.LLM_THREADS,
                    "num_ctx": config.LLM_CONTEXT, "num_predict": config.LLM_MAX_OUTPUT},
    }
    if model["style"] == "nuextract":
        body["messages"] = [{"role": "template", "content": template_text},
                            {"role": "instructions", "content": schemas.NUEXTRACT_RULES},
                            {"role": "user", "content": text}]
    else:
        body["format"] = schemas.json_schema(template)
        body["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": f"Invoice text read by OCR:\n\n{text}{schemas.OUTPUT_REMINDER}"},
        ]
    return body, text, notes


def parse_reply(content: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    candidates = [text]
    if "{" in text:
        candidates.append(text[text.find("{"):text.rfind("}") + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ExtractionFailed("The model did not return valid JSON.", retryable=True)


def finish(reply: dict, text: str, notes: list[str]) -> dict:
    if reply.get("done_reason") == "length":
        raise ExtractionFailed(f"The answer was cut off at {config.LLM_MAX_OUTPUT} tokens. "
                               "Try the Word-doc fields, or raise LLM_MAX_OUTPUT.")
    data = postprocess(parse_reply(reply.get("content", "")))
    fixes = reconcile(data, text)
    usage = {
        "prompt_tokens": reply.get("prompt_eval_count"),
        "output_tokens": reply.get("eval_count"),
        "prompt_seconds": (reply.get("prompt_eval_duration") or 0) / 1e9,
        "generation_seconds": (reply.get("eval_duration") or 0) / 1e9,
    }
    return {"data": data, "warnings": notes + check(data, text), "fixes": fixes, "usage": usage}


# --- Normalising ------------------------------------------------------------------------

def complete(template, value):
    """Return value in the exact shape of the template, with null for anything missing."""
    if isinstance(template, dict):
        if not isinstance(value, dict):
            value = {}
        return {key: complete(item, value.get(key)) for key, item in template.items()}
    if isinstance(template, list):
        items = value if isinstance(value, list) else []
        return [complete(template[0], item) for item in items if item not in (None, {}, "")]
    if isinstance(value, (dict, list)):
        return None
    if isinstance(value, str):
        value = html.unescape(value).strip()
        return None if value.lower() in ("", "null", "none", "n/a") else value
    return value


def _compact(value) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def postprocess(data: dict) -> dict:
    data = complete(TEMPLATE, data)
    for container in data["containers"]:
        if container["container_number"]:
            container["container_number"] = _compact(container["container_number"])
    for field in PORT_FIELDS:
        if isinstance(data["shipment"][field], str):
            data["shipment"][field] = data["shipment"][field][:20].rstrip()
    order = data["customer"]["order_number"]
    if order and order in (data["invoice_metadata"]["invoice_number"], data["shipment"]["bl_number"]):
        data["customer"]["order_number"] = None
    if all(value is None for value in data["port_terminal_details"].values()):
        data["port_terminal_details"] = None
    return data


def duplicate_key(data: dict) -> str | None:
    """Supplier and invoice number, loosely normalised, to spot the same invoice twice."""
    number = _compact(data["invoice_metadata"]["invoice_number"])
    return f"{_compact(data['vendor']['name'])[:6]}|{number}" if number else None


# --- Strict formats ----------------------------------------------------------------------
# Values the OCR text settles on its own: container numbers (ISO 6346 check digit), printed
# exchange rates, ICE numbers and dates. They correct the model's answer only where there is
# no doubt, and feed the checks below.

_CONTAINER = re.compile(r"\b([A-Z]{3}[UJZ])\s?(\d{7})\b")
_RATE = re.compile(r"\b1\s*(€\s*uros?|euros?|EUR|USD|GBP|\$|€)\s*=\s*(\d+(?:[.,]\d+)?)\s*(?:MAD|DHS?)\b", re.I)
_ICE = re.compile(r"\bI\.?\s?C\.?\s?E\b\.?[^\d\n]{0,25}?(\d{13,15})\b")
# The supplier's legal details (capital, trade register, tax ids) usually share a line with its ICE.
_SUPPLIER_LINE = re.compile(r"capital|\bR\.?\s?C\b|\bI\.?\s?F\b|C\.?N\.?S\.?S|\bT\.?\s?P\b|patente", re.I)
_MONTHS = {"jan": 1, "feb": 2, "fev": 2, "mar": 3, "apr": 4, "avr": 4, "may": 5, "mai": 5, "jun": 6,
           "jul": 7, "aug": 8, "aou": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_DATES = [
    (re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b"), "dmy"),
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})[\s.-]*([^\W\d_]{3,9})\.?[\s.,-]*(\d{4}|\d{2})\b"), "dMy"),
    (re.compile(r"\b([^\W\d_]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b"), "Mdy"),
]


def _month(name: str) -> int | None:
    name = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    if name.startswith(("juin", "juil")):
        return 6 if name.startswith("juin") else 7
    return _MONTHS.get(name[:3])


def printed_dates(text: str) -> set:
    """Every date printed in the text, as YYYY-MM-DD; both readings of an ambiguous 03/04."""
    found = set()
    for pattern, order in _DATES:
        for a, b, c in pattern.findall(text):
            if order == "dmy":
                readings = [(c, b, a), (c, a, b)]
            elif order == "ymd":
                readings = [(a, b, c)]
            elif order == "dMy":
                readings = [(c, _month(b), a)]
            else:
                readings = [(c, _month(a), b)]
            for year, month, day in readings:
                try:
                    year = int(year)
                    found.add(date(year + 2000 if year < 100 else year, int(month), int(day)).isoformat())
                except (TypeError, ValueError):
                    pass
    return found


def printed_containers(text: str) -> list[str]:
    """Container numbers in the text that pass their check digit, in order."""
    return list(dict.fromkeys(prefix + digits for prefix, digits in _CONTAINER.findall(text)
                              if valid_container(prefix + digits)))


def _currency(value) -> str:
    code = re.sub(r"\s", "", str(value or "")).upper()
    return "EUR" if code.startswith(("€", "EURO")) else "USD" if code == "$" else code


def printed_rates(text: str) -> dict:
    """Exchange rates printed as "1 EUR = 10.72 MAD": {currency: {rates}}."""
    rates = {}
    for currency, value in _RATE.findall(text):
        rates.setdefault(_currency(currency), set()).add(float(value.replace(",", ".")))
    return rates


def printed_ices(text: str) -> tuple[dict, set]:
    """ICE numbers printed after an ICE label ({value: as printed}), and those of the supplier."""
    found, supplier = {}, set()
    for line in text.splitlines():
        for match in _ICE.finditer(line):
            found.setdefault(int(match.group(1)), match.group(1))
            if _SUPPLIER_LINE.search(line):
                supplier.add(int(match.group(1)))
    return found, supplier


def _ice_value(value) -> int | None:
    digits = _compact(value)
    return int(digits) if digits.isdigit() and 13 <= len(digits) <= 15 else None


def reconcile(data: dict, text: str) -> list[str]:
    """Correct the answer where the document text leaves no doubt. Returns what was changed."""
    fixes = []
    printed = printed_containers(text)
    listed = [c["container_number"] for c in data["containers"]]
    for container in data["containers"]:
        number = container["container_number"]
        if number and not valid_container(number):
            close = [p for p in printed if p not in listed and len(p) == len(number)
                     and sum(a != b for a, b in zip(p, number, strict=True)) == 1]
            if len(close) == 1:
                container["container_number"] = close[0]
                fixes.append(f"Container {number} corrected to {close[0]}: one character off, "
                             f"and {close[0]} is printed and passes its check digit")
    listed = {c["container_number"] for c in data["containers"]}
    for number in printed:
        if number not in listed:
            data["containers"].append(complete(TEMPLATE["containers"][0], {"container_number": number}))
            fixes.append(f"Container {number} added: printed in the document, missing from the answer")

    rates = data["financial_summary"]["exchange_rates"]
    for currency, values in printed_rates(text).items():
        if len(values) != 1:
            continue
        value = next(iter(values))
        involved = [r for r in rates if currency in (_currency(r["from_currency"]), _currency(r["to_currency"]))]
        if not involved:
            rates.append(complete(TEMPLATE["financial_summary"]["exchange_rates"][0],
                                  {"from_currency": currency, "to_currency": "MAD", "rate": value}))
            fixes.append(f"Exchange rate 1 {currency} = {value} MAD added: printed in the document")
        for entry in involved:
            same = isinstance(entry["rate"], (int, float)) and abs(entry["rate"] - value) < 1e-6
            if _currency(entry["from_currency"]) == currency and not same:
                fixes.append(f"Exchange rate for {currency} corrected from {entry['rate']} to {value}, as printed")
                entry["rate"] = value

    ices, supplier = printed_ices(text)
    ice = _ice_value(data["customer"]["ice"])
    others = [value for value in ices if value not in supplier]
    if ice is not None and ice in supplier and len(others) == 1:
        fixes.append(f"Customer ICE {data['customer']['ice']} is the supplier's own; "
                     f"replaced by {ices[others[0]]}, the only other ICE printed")
        data["customer"]["ice"] = ices[others[0]]

    summary = data["financial_summary"]
    ht, tax = summary["subtotal_ht"], summary["total_tax"]
    if summary["total_ttc"] is None and isinstance(ht, (int, float)) and isinstance(tax, (int, float)):
        total = round(ht + tax, 2)
        if total and total in numbers_in(text):
            summary["total_ttc"] = total
            fixes.append(f"total_ttc filled with {total}: subtotal_ht + total_tax, printed in the document")
    return fixes


# --- Checks -----------------------------------------------------------------------------

def numbers_in(text: str) -> set:
    """Every number printed in the text, in either decimal convention."""
    found = set()
    for token in re.findall(r"\d(?:[\d.,]|[   ](?=\d{3}(?!\d)))*", text):
        for part in {token, *token.split()}:
            part = re.sub(r"\s", "", part).rstrip(".,")
            for decimal in (".", ","):
                thousands = "," if decimal == "." else "."
                try:
                    found.add(round(float(part.replace(thousands, "").replace(decimal, ".")), 4))
                except ValueError:
                    pass
    return found


def valid_container(number: str) -> bool:
    """ISO 6346 check digit: catches a misread character in a container number."""
    if not re.fullmatch(r"[A-Z]{4}\d{7}", number):
        return False
    values, code = {}, 10
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if code % 11 == 0:
            code += 1
        values[letter] = code
        code += 1
    total = sum((values[c] if c.isalpha() else int(c)) * 2**i for i, c in enumerate(number[:10]))
    return total % 11 % 10 == int(number[10])


def check(data: dict, text: str) -> list[str]:
    """Things a person should verify. An empty list does not prove the data is right."""
    warnings = []
    source, numbers = _compact(text), numbers_in(text)
    meta, summary = data["invoice_metadata"], data["financial_summary"]

    for name, value in (("supplier name", data["vendor"]["name"]),
                        ("invoice_number", meta["invoice_number"]),
                        ("invoice_date", meta["invoice_date"]),
                        ("total_ttc", summary["total_ttc"])):
        if value is None:
            warnings.append(f"{name} was not found")

    identifiers = [("invoice_number", meta["invoice_number"]),
                   ("bl_number", data["shipment"]["bl_number"]),
                   ("customer ICE", data["customer"]["ice"])]
    identifiers += [("container", c["container_number"]) for c in data["containers"]]
    for name, value in identifiers:
        if value and _compact(value) not in source:
            warnings.append(f"{name} “{value}” is not in the document text")
    for container in data["containers"]:
        number = container["container_number"]
        if number and not valid_container(number):
            warnings.append(f"container “{number}” fails its check digit")
    listed = {c["container_number"] for c in data["containers"]}
    for number in printed_containers(text):
        if number not in listed:
            warnings.append(f"container {number} is printed in the document but not listed")

    for currency, values in printed_rates(text).items():
        given = [r["rate"] for r in summary["exchange_rates"] if _currency(r["from_currency"]) == currency]
        if given and not any(isinstance(r, (int, float)) and any(abs(r - v) < 1e-6 for v in values)
                             for r in given):
            shown = ", ".join(f"{v:g}" for v in sorted(values))
            warnings.append(f"exchange rate for {currency} is not the one printed ({shown})")

    ice = data["customer"]["ice"]
    if ice:
        _, supplier = printed_ices(text)
        if _ice_value(ice) is None:
            warnings.append(f"customer ICE “{ice}” is not an ICE number (15 digits)")
        elif _ice_value(ice) in supplier:
            warnings.append(f"customer ICE {ice} is the supplier's own (printed with its legal details)")
    vendor_ice = (data["vendor"].get("registrations") or {}).get("ice")
    if vendor_ice:
        if _ice_value(vendor_ice) is None:
            warnings.append(f"supplier ICE “{vendor_ice}” is not an ICE number (15 digits)")
        elif ice and _ice_value(vendor_ice) == _ice_value(ice):
            warnings.append(f"supplier ICE {vendor_ice} is the same as the customer's")

    when = meta["invoice_date"]
    if when:
        try:
            date.fromisoformat(str(when))
        except ValueError:
            warnings.append(f"invoice_date “{when}” is not a date in YYYY-MM-DD form")
        else:
            dates = printed_dates(text)
            if dates and str(when) not in dates:
                warnings.append(f"invoice_date {when} is not printed in the document")

    amounts = [(key, summary[key]) for key in
               ("subtotal_ht", "total_tax", "total_ttc", "total_foreign_currency")]
    for index, item in enumerate(data["line_items"], 1):
        amounts += [(f"line {index} {key}", item[key])
                    for key in ("unit_price", "amount_original", "amount_local")]
    for name, value in amounts:
        if isinstance(value, (int, float)) and value and round(abs(value), 4) not in numbers:
            warnings.append(f"{name} {value} is not printed in the document")

    for index, item in enumerate(data["line_items"], 1):
        if item["amount_local"] is None and item["amount_original"] is None:
            warnings.append(f"line {index} “{item['description']}” has no amount")

    before, after = summary["subtotal_ht"], summary["total_ttc"]
    if isinstance(before, (int, float)) and isinstance(after, (int, float)) and 0 < after < before:
        warnings.append(f"total_ttc {after} is smaller than subtotal_ht {before}: "
                        "currencies may be mixed up")
    elif all(isinstance(v, (int, float)) for v in (before, summary["total_tax"], after)):
        gap = after - before - summary["total_tax"]
        # A stamp duty or an untaxed charge (regional tax, disbursement) can sit between them.
        allowed = [summary["stamp_duty"], *(item["amount_local"] for item in data["line_items"])]
        if abs(gap) > 1 and not any(isinstance(a, (int, float)) and abs(gap - a) <= 1 for a in allowed):
            warnings.append(f"subtotal_ht {before} + total_tax {summary['total_tax']} = "
                            f"{before + summary['total_tax']:.2f}, not total_ttc {after}")

    charges = [item["amount_local"] for item in data["line_items"] if item["item_type"] != "TAX"]
    totals = [summary[k] for k in ("subtotal_ht", "total_ttc") if isinstance(summary[k], (int, float))]
    if totals and charges and all(isinstance(v, (int, float)) for v in charges):
        if not any(abs(sum(charges) - total) <= 1 for total in totals):
            warnings.append(f"line amounts add up to {sum(charges):.2f}, not to the invoice total")
    return warnings
