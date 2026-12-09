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


def test_smaller_field_sets_get_the_short_prompt():
    assert schemas.prompt_for(schemas.FULL) == schemas.PROMPT  # the user's own prompt, unchanged
    small = schemas.FIELD_SETS["essential"]["template"]
    prompt = schemas.prompt_for(small)
    assert len(prompt) < len(schemas.PROMPT) * 0.4
    assert "{fields}" not in prompt and "String or null" not in prompt
    assert "shipment\n- transport_mode: SEA, AIR, ROAD, or RAIL" in prompt
    assert "containers[]\n- container_number: Container ID." in prompt
    assert "- exchange_rates[].rate: Conversion rate." in prompt
    assert "\n- quantity\n" in prompt  # a field without a description gets no dangling colon
    assert prompt.count("\n- ") == schemas.count_fields(small)
    body, _, _ = invoice.build_request(_ocr("FACTURE N X1"), "qwen3.5-4b", "essential")
    assert body["messages"][0]["content"] == prompt + schemas.EXTRA_RULES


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


# --- Strict formats: values the text settles without a model ------------------------------

FOOTER = "S.A. au capital de 1 000 000 DHS - RC 123 - IF 456 - CNSS 789 - ICE: 001111111000011"


def _answer(**parts):
    return invoice.postprocess(parts)


def test_printed_dates_read_common_forms():
    dates = invoice.printed_dates("20/03/25  25-NOV-2025  25-Dec-25  Feb 5, 2026  21 janvier 2026  "
                                  "2026-07-03  1er juillet 2026  03/04/2026")
    assert {"2025-03-20", "2025-11-25", "2025-12-25", "2026-02-05", "2026-01-21", "2026-07-03"} <= dates
    assert {"2026-04-03", "2026-03-04"} <= dates  # an ambiguous date counts both ways


def test_missing_and_misread_containers_are_fixed():
    assert not invoice.valid_container("XYZU7654328")
    text = "Container : ABCU1234560; XYZU 7654323  Seal TESTU12345"
    data = _answer(containers=[{"container_number": "XYZU7654328", "container_type": "40RH"}])
    fixes = invoice.reconcile(data, text)
    assert [c["container_number"] for c in data["containers"]] == ["XYZU7654323", "ABCU1234560"]
    assert data["containers"][0]["container_type"] == "40RH"
    assert len(fixes) == 2 and "corrected to XYZU7654323" in fixes[0] and "ABCU1234560 added" in fixes[1]
    assert not any("container" in w for w in invoice.check(data, text))


def test_printed_exchange_rates_are_added_or_corrected():
    text = "Taux  1 EUR = 10.721864 MAD   1 USD = 9,2398 MAD"
    data = _answer(financial_summary={"exchange_rates": [{"from_currency": "€", "to_currency": "MAD", "rate": 10.72}]})
    fixes = invoice.reconcile(data, text)
    rates = {r["from_currency"]: r["rate"] for r in data["financial_summary"]["exchange_rates"]}
    assert rates == {"€": 10.721864, "USD": 9.2398}
    assert "corrected from 10.72 to 10.721864" in fixes[0] and "1 USD = 9.2398 MAD added" in fixes[1]


def test_supplier_ice_taken_as_the_customers_is_replaced():
    text = f"Client : EXEMPLE SARL\nICE client : 002222222000022\n{FOOTER}"
    data = _answer(customer={"ice": "001111111000011"})
    fixes = invoice.reconcile(data, text)
    assert data["customer"]["ice"] == "002222222000022" and "supplier's own" in fixes[0]


def test_supplier_ice_is_only_flagged_when_the_right_one_is_unclear():
    text = f"ICE : 002222222000022\nICE : 003333333000033\n{FOOTER}"
    data = _answer(customer={"ice": "001111111000011"})
    assert invoice.reconcile(data, text) == []
    assert any("supplier's own" in w for w in invoice.check(data, text))
    data = _answer(customer={"ice": "ICE-12"})
    assert any("is not an ICE number" in w for w in invoice.check(data, text))
    data = _answer(customer={"ice": "002222222000022"}, vendor={"registrations": {"ice": "002222222000022"}})
    assert any("supplier ICE 002222222000022 is the same as the customer's" in w for w in invoice.check(data, text))
    data = _answer(vendor={"registrations": {"ice": "01030353"}})
    assert any("supplier ICE “01030353” is not an ICE number" in w for w in invoice.check(data, text))


def test_missing_total_is_filled_only_when_printed():
    data = _answer(financial_summary={"subtotal_ht": 1000.0, "total_tax": 200.0})
    assert invoice.reconcile(data, "Total HT 1.000,00  TVA 200,00") == []
    fixes = invoice.reconcile(data, "Total HT 1.000,00  TVA 200,00  Total TTC 1.200,00")
    assert data["financial_summary"]["total_ttc"] == 1200.0 and "total_ttc filled" in fixes[0]


def test_totals_and_dates_are_checked_against_the_text():
    text = "Date : 16/01/2026  HT 1.000,00  TVA 200,00  Timbre 20,00  TTC 1.250,00  1.220,00"
    data = _answer(invoice_metadata={"invoice_date": "2026-01-17"},
                   financial_summary={"subtotal_ht": 1000.0, "total_tax": 200.0, "total_ttc": 1250.0})
    warnings = " | ".join(invoice.check(data, text))
    assert "invoice_date 2026-01-17 is not printed" in warnings
    assert "= 1200.00, not total_ttc 1250.0" in warnings
    # A stamp duty between them is expected.
    data["financial_summary"].update(total_ttc=1220.0, stamp_duty=20.0)
    data["invoice_metadata"]["invoice_date"] = "2026-01-16"
    warnings = " | ".join(invoice.check(data, text))
    assert "total_ttc" not in warnings and "invoice_date" not in warnings
    data["invoice_metadata"]["invoice_date"] = "16/01/2026"
    assert any("not a date in YYYY-MM-DD form" in w for w in invoice.check(data, text))


def test_a_consistent_answer_is_left_alone():
    text = f"ICE client : 002222222000022\nContainer ABCU1234560\n1 EUR = 10,5 MAD\n{FOOTER}"
    data = _answer(customer={"ice": "002222222000022"}, containers=[{"container_number": "ABCU1234560"}],
                   financial_summary={"exchange_rates": [{"from_currency": "EUR", "to_currency": "MAD", "rate": 10.5}]})
    assert invoice.reconcile(data, text) == []


def test_finish_reports_the_fixes():
    reply = {"content": '{"containers": []}', "done_reason": "stop"}
    output = invoice.finish(reply, "Container ABCU1234560", [])
    assert output["data"]["containers"][0]["container_number"] == "ABCU1234560"
    assert output["fixes"] == ["Container ABCU1234560 added: printed in the document, missing from the answer"]
