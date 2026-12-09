"""Score the responses of a model comparison against data/bench/truth.json.

Usage: python scripts/bench_score.py RESPONSES_FOLDER [-v]
"""
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import invoice  # noqa: E402


def compact(value):
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def score(data, truth):
    """Return {field: correct?} and (line amounts found, line amounts expected)."""
    meta, ship, money = data["invoice_metadata"], data["shipment"], data["financial_summary"]
    def same(got, want):
        return compact(got) == compact(want)

    def place(got, wanted):
        return any(compact(w) in compact(got) for w in wanted)

    bl = ship["bl_number"]
    fields = {
        "invoice_number": same(meta["invoice_number"], truth["invoice_number"]),
        "invoice_date": meta["invoice_date"] == truth["invoice_date"],
        "bl_number": same(bl, truth["bl_number"]),
        "order_number": same(data["customer"]["order_number"], truth["order_number"]),
        "customer_ice": same(data["customer"]["ice"], truth["customer_ice"]),
        "containers": sorted(compact(c["container_number"]) for c in data["containers"] if c["container_number"])
                      == sorted(truth["containers"]),
        "vessel": place(ship["vessel"], [truth["vessel"]]) if truth["vessel"] else not ship["vessel"],
        "port_of_loading": place(ship["port_of_loading"], truth["pol"]),
        "port_of_discharge": place(ship["port_of_discharge"], truth["pod"]),
        "total_ttc": money["total_ttc"] == truth["total_ttc"],
        "exchange_rates": sorted(r["rate"] for r in money["exchange_rates"] if r["rate"]) == sorted(truth["rates"]),
    }
    got = Counter()
    for line in data["line_items"]:
        value = line["amount_local"] if line["amount_local"] is not None else line["amount_original"]
        if isinstance(value, (int, float)) and value:
            got[round(value, 2)] += 1
    want = Counter(round(v, 2) for v in truth["lines"])
    return fields, sum((got & want).values()), sum(want.values()), sum(got.values())


def main():
    truth = json.loads((ROOT / "data" / "bench" / "truth.json").read_text())
    totals = defaultdict(lambda: defaultdict(float))
    for path in sorted(Path(sys.argv[1]).glob("*.json")):
        model, name = path.stem.split("__")
        name = next(n for n in truth if n.replace(" ", "_") == name)
        reply = json.loads(path.read_text())
        total = totals[model]
        total["runs"] += 1
        total["seconds"] += reply["wall_seconds"]
        total["fields"] += 11
        total["lines"] += len(truth[name]["lines"])
        try:
            content = reply["message"]["content"]
            data = invoice.postprocess(json.loads(content[content.index("{"):content.rindex("}") + 1]))
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            total["failed"] += 1
            print(model, name, "NO USABLE JSON", reply.get("error") or reply.get("done_reason") or error)
            continue
        fields, found, _, produced = score(data, truth[name])
        total["right"] += sum(fields.values())
        total["found"] += found
        total["extra"] += produced - found
        wrong = [k for k, ok in fields.items() if not ok]
        print(f"{model} | {name} | {reply['wall_seconds']:.0f}s | fields {sum(fields.values())}/11 | "
              f"lines {found}/{len(truth[name]['lines'])} (+{produced - found} wrong) | "
              f"in {reply.get('prompt_eval_count')} out {reply.get('eval_count')} | wrong: {wrong}")
        if "-v" in sys.argv:
            print("   ", {"no": data["invoice_metadata"]["invoice_number"], "bl": data["shipment"]["bl_number"],
                          "order": data["customer"]["order_number"], "ttc": data["financial_summary"]["total_ttc"]})
    print()
    for model, t in totals.items():
        print(f"TOTAL {model}: fields {t['right']:.0f}/{t['fields']:.0f}, "
              f"line amounts {t['found']:.0f}/{t['lines']:.0f} "
              f"(+{t['extra']:.0f} wrong), mean {t['seconds'] / t['runs']:.0f}s, failed {t['failed']:.0f}")


if __name__ == "__main__":
    main()
