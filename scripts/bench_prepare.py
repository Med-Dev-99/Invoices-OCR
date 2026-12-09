"""Write the exact requests the app would send, one per (model setup, invoice), for a comparison.

Usage: python scripts/bench_prepare.py OCR_JSON_FOLDER OUT_FOLDER [model:fields ...]
Invoice names come from data/bench/truth.json; OCR_JSON_FOLDER holds each invoice's OCR result
as <name>.json. Then send them with bench_run.py and score with bench_score.py.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import invoice, schemas  # noqa: E402

DEFAULT = [f"{model}:{fields}" for model in schemas.MODELS for fields in schemas.FIELD_SETS]


def main():
    source, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    setups = [item.split(":") for item in (sys.argv[3:] or DEFAULT)]
    for name in json.loads((ROOT / "data" / "bench" / "truth.json").read_text()):
        result = json.loads((source / f"{name}.json").read_text())
        for model, fields in setups:
            body, _, notes = invoice.build_request(result, model, fields)
            body["stream"] = False
            (out / f"{model}-{fields}__{name.replace(' ', '_')}.json").write_text(json.dumps(body, ensure_ascii=False))
            for note in notes:
                print(f"{name}: {note}")


if __name__ == "__main__":
    main()
