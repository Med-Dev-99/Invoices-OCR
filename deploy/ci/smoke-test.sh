#!/usr/bin/env bash
# Starts the app image on its own (no model server) and checks that it works end to end:
# it becomes healthy, reads a sample invoice with OCRia-nano-1, reports its state and
# serves its metrics. Used by CI before an image is published; works locally too.
#
#   deploy/ci/smoke-test.sh IMAGE
set -euo pipefail

image=${1:?usage: deploy/ci/smoke-test.sh IMAGE}
name=ocr-smoke-$$
port=${SMOKE_PORT:-18000}
base=http://127.0.0.1:$port
sample=$(dirname "$0")/../../samples/invoice_fr.png

cleanup() {
  docker logs "$name" >smoke.log 2>&1 || true
  docker rm -f "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

json() { python3 -c "import json, sys; data = json.load(sys.stdin); print($1)"; }

echo "Starting $image"
docker run -d --name "$name" -p "127.0.0.1:$port:8000" \
  -e LLM_URL=http://127.0.0.1:9 -e LLM_PULL_MISSING=false "$image" >/dev/null

for _ in $(seq 60); do
  curl -fsS "$base/api/health" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "$base/api/health" >/dev/null || { echo "The app did not become healthy"; exit 1; }
echo "Healthy"

job=$(curl -fsS -F "files=@$sample" --form-string runs=none "$base/api/jobs" \
  | json 'data["results"][0]["job_id"]')
echo "Uploaded the sample as $job"

status=
for _ in $(seq 60); do
  status=$(curl -fsS "$base/api/jobs/$job" | json 'data["status"]')
  case $status in read | done | failed | cancelled) break ;; esac
  sleep 2
done
[ "$status" = read ] || { echo "Reading ended as '$status', expected 'read'"; exit 1; }

curl -fsS "$base/api/jobs/$job/ocr" \
  | json '"FACTURE" in " ".join(page["text"] for page in data["pages"]) or sys.exit("FACTURE not found in the text")' \
  >/dev/null
echo "Read the sample: the text has FACTURE"

# Not ready without a model server: the endpoint must say so (503) and list its checks.
code=$(curl -s -o ready.json -w '%{http_code}' "$base/api/ready")
[ "$code" = 503 ] || { echo "/api/ready answered $code without a model server, expected 503"; exit 1; }
json '"\n".join("  " + check["name"] + ": " + check["status"] for check in data["checks"])' <ready.json
rm -f ready.json

docker exec "$name" python -c "
import urllib.request
text = urllib.request.urlopen('http://127.0.0.1:9101/metrics', timeout=5).read().decode()
assert 'ocr_documents' in text and 'ocr_tasks_total' in text, 'metrics are missing'
"
echo "Metrics served"
echo "Smoke test passed"
