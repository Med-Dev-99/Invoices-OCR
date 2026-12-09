"""Send prepared requests to an Ollama server, one at a time. Standard library only.

Usage: python3 bench_run.py REQUESTS_FOLDER RESPONSES_FOLDER OLLAMA_URL
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

source, target, url = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
target.mkdir(exist_ok=True)
# One model at a time, in this order, so each is loaded only once.
for path in sorted(source.glob("*.json")):
    if (target / path.name).exists():
        continue
    request = urllib.request.Request(f"{url}/api/chat", path.read_bytes(), {"Content-Type": "application/json"})
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=1500) as response:
            reply = json.load(response)
    except Exception as error:
        body = error.read().decode()[:300] if hasattr(error, "read") else ""
        reply = {"error": f"{error} {body}"}
    reply["wall_seconds"] = time.time() - started
    (target / path.name).write_text(json.dumps(reply, ensure_ascii=False))
    print(path.stem, f"{reply['wall_seconds']:.0f}s", reply.get("error", reply.get("done_reason")), flush=True)
