"""Invoice post-processing and checks. The language model itself is not called."""
from app import config, invoice, schemas


def test_template_comes_from_the_prompt():
    assert {"vendor", "line_items", "financial_summary"} <= set(invoice.TEMPLATE)


def test_postprocess_fills_nulls_and_applies_rules():
    data = invoice.postprocess({
        "containers": [{"container_number": "CSQU 305438-3"}],
        "shipment": {"port_of_loading": "A VERY LONG PORT NAME INDEED", "voyage": "null"},
        "vendor": {"name": "A &amp; B", "unknown_key": 1},
    })
    assert data["containers"][0]["container_number"] == "CSQU3054383"
    assert data["shipment"]["port_of_loading"] == "A VERY LONG PORT NAM"
    assert data["shipment"]["voyage"] is None
    assert data["vendor"]["name"] == "A & B"
    assert "unknown_key" not in data["vendor"]
    assert data["invoice_metadata"]["invoice_number"] is None
    assert data["port_terminal_details"] is None


def test_container_check_digit():
    assert invoice.valid_container("CSQU3054383")
    assert not invoice.valid_container("CSQU3054384")


def test_numbers_in_both_conventions():
    numbers = invoice.numbers_in("10.777,60 and 27,584.55 and 96 525,00 and -1,317.5")
    assert {10777.6, 27584.55, 96525.0, 1317.5} <= numbers


def test_schema_requires_core_fields():
    schema = schemas.json_schema(invoice.TEMPLATE)
    for section, keys in schemas.REQUIRED.items():
        node = schema if not section else schema["properties"][section]
        node = node.get("items", node)
        assert set(keys) <= set(node["properties"]) and node["required"] == list(keys)


def test_order_number_copied_from_invoice_number_is_dropped():
    data = invoice.postprocess({"customer": {"order_number": "X1"},
                                "invoice_metadata": {"invoice_number": "X1"}})
    assert data["customer"]["order_number"] is None


def test_swapped_currency_totals_are_flagged():
    data = invoice.postprocess({"financial_summary": {"subtotal_ht": 59292.0, "total_ttc": 5400.0}})
    assert any("currencies" in w for w in invoice.check(data, "59.292,00 5.400,00"))


def test_check_flags_invented_values():
    text = "FACTURE N X1 total 120,00 line 100,00"
    data = invoice.postprocess({
        "invoice_metadata": {"invoice_number": "X1", "invoice_date": "2026-01-01"},
        "financial_summary": {"total_ttc": 999.0},
        "line_items": [{"description": "line", "amount_local": 100.0}],
    })
    warnings = " | ".join(invoice.check(data, text))
    assert "total_ttc 999.0 is not printed" in warnings
    assert "add up to 100.00" in warnings
    assert "invoice_number" not in warnings


def test_word_doc_fields_are_a_subset_with_the_same_shape():
    small = schemas.FIELD_SETS["essential"]["template"]
    assert schemas.count_fields(small) < schemas.count_fields(schemas.FULL) / 2
    assert list(small) == [key for key in schemas.FULL if key in small]
    assert set(small["line_items"][0]) <= set(schemas.FULL["line_items"][0])
    assert small["vendor"]["registrations"] == {"ice": schemas.FULL["vendor"]["registrations"]["ice"]}
    # Required keys of the full schema that the subset does not have are not required.
    schema = schemas.json_schema(small)
    assert "bank_details" not in schema["required"]


def test_nuextract_template_types():
    template = schemas.nuextract_template(schemas.FULL)
    assert template["shipment"]["transport_mode"] == ["SEA", "AIR", "ROAD", "RAIL"]
    assert template["financial_summary"]["total_ttc"] == "number"
    assert template["invoice_metadata"]["invoice_date"] == "date"
    assert template["line_items"][0]["description"] == "string"
    assert template["invoice_metadata"]["invoice_number"] == "verbatim-string"


def _ocr(*texts):
    return {"pages": [{"page": n, "text": t} for n, t in enumerate(texts, 1)]}


def test_build_request_for_each_model_style():
    ocr = _ocr("FACTURE N X1      BL ABC123\n\n\n\nTotal   120,00")
    body, text, notes = invoice.build_request(ocr, "nuextract3", "essential")
    assert [m["role"] for m in body["messages"]] == ["template", "instructions", "user"]
    assert "FACTURE N X1      BL ABC123" in text and "\n\n\n" not in text  # spacing kept
    assert body["options"]["num_gpu"] == 0 and body["think"] is False and not notes
    body, _, _ = invoice.build_request(ocr, "qwen3.5-4b", "full")
    assert body["format"]["type"] == "object" and body["messages"][0]["role"] == "system"
    assert body["model"] == config.LLM_QWEN_MODEL


def test_long_documents_are_cut_with_a_note():
    conditions = "General conditions of carriage apply. " * 200
    text, notes = invoice.document_text(_ocr("A" * 3000, conditions, "B" * 3000), max_chars=4000)
    assert "PAGE 1" in text and "PAGE 3" not in text
    assert any("general conditions" in n for n in notes) and any("not sent" in n for n in notes)


def test_cut_off_answer_is_not_retryable():
    try:
        invoice.finish({"done_reason": "length", "content": "{"}, "", [])
    except invoice.ExtractionFailed as error:
        assert not error.retryable and "cut off" in str(error)
    else:
        raise AssertionError("expected ExtractionFailed")


def test_invalid_json_is_retryable():
    try:
        invoice.parse_reply("not json")
    except invoice.ExtractionFailed as error:
        assert error.retryable
    else:
        raise AssertionError("expected ExtractionFailed")


def test_duplicate_key_is_loose():
    a = invoice.postprocess({"vendor": {"name": "CMA CGM Maroc"}, "invoice_metadata": {"invoice_number": "INV-001"}})
    b = invoice.postprocess({"vendor": {"name": "CMA-CGM MAROC SA"}, "invoice_metadata": {"invoice_number": "inv 001"}})
    assert invoice.duplicate_key(a) == invoice.duplicate_key(b) == "CMACGM|INV001"


def _row(*cells):
    """One line of OCR text with each (column, text) cell at its column."""
    line = ""
    for column, text in cells:
        line = line.ljust(column) + text
    return line


def test_labels_are_joined_to_the_values_under_them():
    text = "\n".join([
        _row((4, "BL No:"), (70, "INVOICE"), (125, "COPY")),
        _row((18, "XYZ0000001"), (70, "ABC0000002")),
        _row((4, "Client:"), (17, "0000000001/001")),
    ])
    lines = invoice.pair_header_rows(text).splitlines()
    assert lines[0] == "    BL No: XYZ0000001    INVOICE: ABC0000002    COPY"
    assert lines[1].strip() == "Client:      0000000001/001"


def test_quantities_and_labelled_cells_keep_their_place():
    text = "\n".join([
        _row((0, "BROKER"), (40, "WEIGHT"), (55, "PACKAGES")),
        _row((40, "120.00 KG"), (55, "4 PLT"), (80, "Cancellation of: ABC0000003")),
    ])
    assert invoice.pair_header_rows(text) == (
        "BROKER    WEIGHT: 120.00 KG    PACKAGES: 4 PLT    Cancellation of: ABC0000003")


def test_addresses_tables_and_labelled_rows_are_left_alone():
    address = "\n".join([
        _row((4, "Payable à:"), (22, "SOME CARRIER"), (70, "Doit:"), (90, "SOME CLIENT")),
        _row((22, "1 AVENUE DES PINS"), (90, "ROUTE 5 KM 2")),
    ])
    table = "\n".join([
        _row((0, "Qty"), (10, "Price"), (20, "Amount")),
        _row((0, "1"), (10, "10.00"), (20, "10.00")),
        _row((0, "2"), (10, "5.00"), (20, "10.00")),
    ])
    labelled = "\n".join([
        _row((4, "Port de chargement : AGADIR"), (40, "Port de déchargement : ROTTERDAM")),
        _row((4, "Date de départ : 12/01/2026"), (40, "ETA :"), (52, "19/01/2026")),
    ])
    unclear = "\n".join([
        _row((0, "Ref"), (20, "Code")),
        _row((10, "12345")),
    ])
    for text in (address, table, labelled, unclear):
        assert invoice.pair_header_rows(text) == text


def test_document_text_pairs_before_squeezing_spaces():
    page = "\n".join([_row((4, "BL No:"), (90, "INVOICE")), _row((18, "XYZ0000001"), (90, "ABC0000002"))])
    text, _ = invoice.document_text(_ocr(page))
    assert "BL No: XYZ0000001    INVOICE: ABC0000002" in text
