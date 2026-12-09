# Invoices OCR

[![CI/CD](https://github.com/Med-Dev-99/Invoices-OCR/actions/workflows/ci.yml/badge.svg)](https://github.com/Med-Dev-99/Invoices-OCR/actions/workflows/ci.yml)

Reads logistics invoices (PDF or image) with [OCRia-nano-1](https://huggingface.co/llamaindex/OCRia-nano-1)
and fills a unified invoice JSON with a small local language model. Everything runs on CPU.
It comes with a persistent queue, a review screen, monitoring pages, Prometheus alerts and a
Grafana dashboard.

```
upload ─▶ checks (type, size, duplicate, disk, queue room)
       ─▶ queue (SQLite) ─▶ reading: OCRia-nano-1, 2 at a time ─▶ text, tables, boxes, page images
                         ─▶ extraction: one model run at a time (Ollama, CPU) ─▶ JSON + automatic checks
       ─▶ review and correct ─▶ CSV / JSON export
```

## Pages

| Page | What it does |
|---|---|
| **Documents** `/` | Upload many files at once and choose the model setups for each upload. Duplicate files are flagged, with "upload anyway". Filter, search, export CSV (one row per charge or per invoice) or JSON. |
| **Document** `/jobs/{id}` | Page images with the OCR boxes, the processing steps (with queue position, estimated start and end, cancel, retry, move to front), the extracted invoice with its warnings, correction and review, a side-by-side comparison of several extractions, and OCR tables, text and timeline. |
| **Queue** `/queue` | Pause and resume, running tasks with progress, waiting tasks with position, estimated times and the reason they wait, recent failures with retry, bulk retry and cancel, default model setups. |
| **Monitoring** `/monitor` | Health checks, Prometheus alerts, totals, activity charts (24 h and 14 days), per model setup speed and quality, suppliers, frequent errors, server resources, model server state, event log. |
| **API** `/docs` | Everything above as JSON. |

## Model setups

Each extraction is one of four setups, chosen per upload (several at once is fine) or later on
the document page:

| Model | Field set | Time per invoice on the VPS (4 cores) |
|---|---|---|
| NuExtract3 4B (`numind/nuextract3:q4_k_m`) | Full schema (`app/invoice_prompt.txt`), 151 fields | about 2.5 min |
| NuExtract3 4B | Word-doc fields (the fields of the ordonnancement process), 52 fields | about 1 to 1.5 min |
| Qwen3.5 4B (`qwen3.5:4b`) | Full schema | about 2.5 min |
| Qwen3.5 4B | Word-doc fields, with the short prompt (`app/word_doc_prompt.txt`) | about 1 to 1.5 min |

Most of the time is spent writing the answer (about 20 tokens/s), so fewer fields is the biggest
saving; reading the prompt comes next (about 55 tokens/s). For the Word-doc fields Qwen gets a
short prompt: the rules of the full prompt that still apply, and the fields one per line. On the
5 invoices with known answers it found the same 54 of 55 key fields and 25 of 25 line amounts as
the full prompt, and read for 43 s instead of 63 s. Small wording changes to it moved amounts
between columns on some invoices: re-test on those 5 invoices after editing it.

On the 7 test invoices both models found 49 to 51 of 55 key fields. Missing models are
downloaded by the app on first start.

**Corrected from the text.** Some values have a strict format the OCR text settles on its own,
so the answer is fixed where the text leaves no doubt, and each fix is listed on the Document
page: container numbers printed but missing are added, and one misread character is corrected
when the printed number passes its ISO 6346 check digit; exchange rates printed as
`1 EUR = 10.72 MAD` are added or corrected; a customer ICE that is the supplier's own (printed
with its capital, RC, IF, CNSS) is replaced by the only other ICE printed; a missing TTC total
is filled when HT + TVA is printed. Fields without a strict format (invoice number, vessel,
ports) are left to the model: in tests, rules for them picked wrong text on new layouts.

**Verify the values before using them.** The warnings catch some mistakes (values not printed
in the document, container check digits, containers or exchange rates printed but not in the
answer, a customer ICE that is the supplier's, an invoice date not printed, HT + TVA not equal
to TTC, line totals that do not add up, same supplier and invoice number as another document).
No warning does not prove the result is right.

## What the queue handles

- Order: urgent tasks and those moved to the front first, then the oldest. Extractions with the
  model setup already in memory go first, so the model is not reloaded and reuses the
  instructions it has already read (about 20–30 s saved each time); a task is passed over for
  that only during its first 15 minutes (`LLM_GROUP_WAIT_S`). The Queue page shows the real
  order and marks the tasks moved up.
- Restarts: tasks that were running go back to the queue, and fail after 3 interruptions.
- The model server down or a model missing: extractions wait, the reason is shown, and the
  model is downloaded again with growing delays between attempts.
- Lost connection or invalid JSON from the model: retried up to 3 attempts. An answer cut off
  at the token limit or a timeout is not retried (it would fail the same way).
- Password-protected, damaged, blank or unsupported files: refused or failed with a clear
  message; their extractions are not run.
- Cancelling a running extraction stops the model at once. A running reading stops when the
  page being read is done.
- Deleting a document while it is processed, a full queue (`OCR_MAX_WAITING`), low disk
  (`OCR_MIN_FREE_DISK_MB`), too many or too large files.
- Retention: original files are deleted after `OCR_FILE_RETENTION_DAYS` (readings and
  extractions are kept); whole documents after `OCR_JOB_RETENTION_DAYS` (0 keeps them).

## Deployment

The stack is `docker-compose.yml`: the app, Ollama, Prometheus, Grafana and node-exporter, each
with CPU and memory caps and a low priority, because the server is shared. Every port is bound
to 127.0.0.1, so nothing is reachable from the internet.

### The pipeline

`.github/workflows/ci.yml` runs on every pull request and every push to `main`:

| Job | What it checks |
|---|---|
| Lint & config checks | ruff, JavaScript syntax, shellcheck, the Grafana dashboard matches its generator, `promtool` on the Prometheus config and alert rules, `docker compose config` |
| Secret scan | gitleaks over the whole history |
| Tests | pytest: real OCR with OCRia-nano-1, a fake model server |
| Docker image | builds the image once, starts it and has it read a sample invoice end to end (`deploy/ci/smoke-test.sh`), then a CVE scan (grype; fixable High or Critical fail the build) |
| Deploy to production | `main` only, after everything above: ships that same image to the server and activates it |

The deploy goes through `deploy/server/ocr-invoices-gateway`, a root-owned script on the server.
The CI key belongs to the user `ocr-invoices-deploy` and can run that script and nothing else. The
script only accepts an image named `ocr-invoices-app:<commit>` whose labels point to this
repository and commit. It tags it `ocr-invoices-app:current` and restarts the app. Then it checks
that the app answers with the new commit in `/api/health`; if not, the previous image comes back.
The model server, Prometheus and Grafana are not touched. Tasks that were running start again
after the restart. The last 3 images stay on the server.

**Rollback:** Actions → Rollback → Run workflow (back to the previous commit). On the server,
`SSH_ORIGINAL_COMMAND=status /usr/local/sbin/ocr-invoices-gateway` prints what is deployed; the
log is `/opt/ocr-invoices/logs/gateway.log`.

### Setting it up (once)

1. On the server, create `/opt/ocr-invoices/.env` from `.env.example` and set the Grafana password.
2. Make a key for CI and install the server side (gateway, compose file, monitoring config, deploy
   user, sudo rule, sshd drop-in; the script checks sshd before reloading it):

   ```bash
   ssh-keygen -t ed25519 -N "" -C "github-actions:Med-Dev-99/Invoices-OCR" -f ~/.ssh/ocr-invoices-ci
   ```

   ```bash
   DEPLOY_HOST=root@SERVER deploy/server/setup.sh --ci-key ~/.ssh/ocr-invoices-ci.pub
   ```

3. In GitHub → Settings → Environments → `production` (limit it to the `main` branch), add the
   secrets `DEPLOY_HOST` (`ocr-invoices-deploy@SERVER`), `DEPLOY_KNOWN_HOSTS` (the line the
   script prints) and `DEPLOY_SSH_KEY` (the private key), and the repository variable
   `DEPLOY_ENABLED=true`. Until then the deploy job is skipped and the rest of CI still runs.

After a change to `docker-compose.yml` or `monitoring/`, run the setup script again (without
`--ci-key`): CI deploys app images only, never server configuration. When the script changes,
running it again also updates the gateway.

### Using it

Open the tunnel from your computer and keep it open while you use the app:

```bash
ssh -N -L 8095:127.0.0.1:8095 -L 3095:127.0.0.1:3095 -L 9095:127.0.0.1:9095 root@SERVER
```

- App: http://localhost:8095 (the Monitoring page shows the deployed commit)
- Grafana: http://localhost:3095 (dashboard "Invoice OCR"; anonymous viewers, admin password in `.env`)
- Prometheus: http://localhost:9095 (Alerts page)

Alerts are listed in Prometheus, Grafana and the app's Monitoring page. None is sent by e-mail
or chat yet: that needs Alertmanager and a receiver.

## Run locally (development)

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/lit models pull ocria-nano
.venv/bin/uvicorn app.main:app --port 8000
```

Needs ImageMagick, and an Ollama server at `LLM_URL` for extractions (reading works without).

```bash
.venv/bin/python -m pytest
```

```bash
.venv/bin/ruff check .
```

The tests read real documents with OCRia-nano-1 and use a fake model server. To try the image the
way CI does: `docker build --build-arg GIT_SHA=dev -t ocr-invoices-app:dev .` then
`deploy/ci/smoke-test.sh ocr-invoices-app:dev`.

Dependencies: edit `requirements.txt`, then regenerate the pinned list used by the image and CI:

```bash
uv pip compile requirements.txt --python-version 3.12 --python-platform x86_64-unknown-linux-gnu --no-header -o requirements-lock.txt
```

## Settings (environment)

| Setting | Default | |
|---|---|---|
| `OCR_BACKEND` | `ocria-nano` | `tesseract` switches the reader (languages in `OCR_LANGUAGES`, `fra+eng`) |
| `OCR_WORKERS` | 2 | documents read at once |
| `OCR_MAX_PAGES` | 30 | pages read per document |
| `OCR_TIMEOUT_S` | 180 | per document |
| `OCR_MAX_UPLOAD_MB`, `OCR_MAX_FILES_PER_UPLOAD` | 25, 50 | |
| `OCR_MAX_WAITING` | 500 | tasks waiting before uploads are refused |
| `OCR_MAX_ATTEMPTS` | 3 | |
| `OCR_FILE_RETENTION_DAYS`, `OCR_JOB_RETENTION_DAYS` | 90 (compose), 0 | 0 keeps forever |
| `LLM_URL` | `http://127.0.0.1:11435` | Ollama |
| `LLM_DEFAULT_MODEL`, `LLM_DEFAULT_FIELDS` | `nuextract3`, `full` | until another default is saved on the Documents page |
| `LLM_THREADS`, `LLM_CONTEXT`, `LLM_MAX_OUTPUT` | 4, 20480, 8000 | |
| `LLM_READ_TIMEOUT_S` | 900 | |
| `LLM_PULL_MISSING` | true | download missing models |
| `LLM_GROUP_WAIT_S` | 900 | how long an extraction can be passed over for the model in memory; 0 turns grouping off |
| `OCR_METRICS_PORT` | 9101 | Prometheus metrics, 0 to disable |
| `APP_REVISION` | set by the image build | the commit shown in `/api/health` and on the Monitoring page |

In `.env` on the server, read by `docker-compose.yml`: `APP_CPUS`, `APP_MEMORY`, `OLLAMA_CPUS`,
`OLLAMA_MEMORY` (2, 2g, 4, 5g) and `OLLAMA_CACHE_RAM_MB` (512): the memory the model runner may
use to reuse recent prompts, about 250 MB per invoice. Keep it well under `OLLAMA_MEMORY`: at its
own default of 8 GB the runner was killed for lack of memory after a few invoices in a row.
A change to `docker-compose.yml` reaches the server with `deploy/server/setup.sh`, not with CI.

## Files

- `app/` the service: `main.py` (API, pages), `store.py` (SQLite queue), `workers.py`
  (reading, extraction, model watcher, retention), `invoice.py` (requests, parsing, checks),
  `schemas.py` (field sets and models), `stats.py` (estimates, monitoring), `static/` (pages).
- `app/invoice_prompt.txt` the prompt and schema; edit it to change the extraction.
- `app/word_doc_prompt.txt` the short prompt Qwen gets for the Word-doc fields: the rules of
  the full prompt that still apply, with the fields filled in from the schema.
- `monitoring/` Prometheus config, alert rules, Grafana provisioning; the dashboard is
  generated by `scripts/make_dashboard.py`.
- `scripts/bench_*.py` the model comparison: prepare the app's requests, send them, score.
- `.github/workflows/` CI/CD and rollback; `.github/dependabot.yml` monthly update proposals.
- `deploy/ci/` the smoke test and the deploy client used by CI; `deploy/server/` the gateway and
  the setup script for the server.

## Limits

- Supplier charge names are not yet mapped to ERP articles.
- Born-digital PDFs use their text layer, so OCR confidence says little about them.
- A stamp across a table can scramble the table view; the text view is more reliable there.
- No login: keep it behind the SSH tunnel.

## License of the OCR model

OCRia-nano-1 has its own [model license](https://huggingface.co/llamaindex/OCRia-nano-1/blob/main/LICENSE),
not an open-source one. As summarised from it: free for research and personal use, and for
commercial use by organisations under USD 2M revenue and under USD 2M funding, but **not** as
part of a document parsing or OCR service competing with LlamaIndex's LlamaParse/LlamaCloud.
Attribution is required. `OCR_BACKEND=tesseract` is the fallback if that does not fit.
