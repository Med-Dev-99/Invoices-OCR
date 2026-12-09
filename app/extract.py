"""Turn a LiteParse result into plain JSON: pages, tables and key/value fields.

OCRia-nano-1 predicts layout and tables. It does not understand what a field
means, so the "fields" here are a simple rule: lines shaped like "Label: value".
"""
import re

FIELD = re.compile(r"^\s*([^:：]{2,40}?)\s*[:：]\s*(?!//)(\S.*?)\s*$")
TABLE_KINDS = {"table", "merged_table"}


def _box(rect):
    if rect is None:
        return None
    return [round(rect.x, 1), round(rect.y, 1), round(rect.width, 1), round(rect.height, 1)]


def _inside(item, box) -> bool:
    if box is None:
        return False
    x, y = item.x + item.width / 2, item.y + item.height / 2
    return box.x <= x <= box.x + box.width and box.y <= y <= box.y + box.height


def _table(block, page_num):
    rows = [[cell.text for cell in row] for row in (block.rows or [])]
    if block.header:
        header = [cell.text for cell in block.header]
    else:
        header, rows = (rows[0], rows[1:]) if rows else ([], [])
    return {"page": page_num, "header": header, "rows": rows}


def find_field(line: str):
    match = FIELD.match(line)
    if not match or not any(char.isalpha() for char in match.group(1)):
        return None
    return match.group(1), match.group(2)


def structure(result) -> dict:
    pages, tables, fields, confidences = [], [], [], []
    for page in result.pages:
        table_boxes = []
        blocks = []
        for block in page.blocks or []:
            entry = {"kind": block.kind, "bbox": _box(block.bbox)}
            if block.kind in TABLE_KINDS:
                table = _table(block, page.page_num)
                entry["kind"] = "table"
                entry["table"] = len(tables)
                tables.append(table)
                table_boxes.append(block.bbox)
            else:
                entry["text"] = block.text or "\n".join(block.lines or [])
            blocks.append(entry)

        lines = []
        for item in page.text_items:
            confidence = None if item.confidence is None else round(item.confidence, 3)
            if confidence is not None:
                confidences.append(confidence)
            lines.append({
                "text": item.text,
                "bbox": [round(v, 1) for v in (item.x, item.y, item.width, item.height)],
                "confidence": confidence,
            })
            if any(_inside(item, box) for box in table_boxes):
                continue
            found = find_field(item.text)
            if found:
                fields.append({"page": page.page_num, "label": found[0], "value": found[1],
                               "confidence": confidence})

        pages.append({
            "page": page.page_num,
            "width": page.width,
            "height": page.height,
            "markdown": page.markdown,
            "text": page.text,
            "blocks": blocks,
            "lines": lines,
        })
    return {
        "total_pages": result.total_pages,
        "mean_confidence": round(sum(confidences) / len(confidences), 3) if confidences else None,
        "markdown": result.text,
        "fields": fields,
        "tables": tables,
        "pages": pages,
    }
