# Python MCP Sandbox

A **ChatGPT-style Python code interpreter** you can run next to your own backend.

The model writes Python. This service runs it in a jail: persistent kernel, `/workspace` files, no `pip`. You get stdout, stderr, and the files the code created — same loop as Advanced Data Analysis / Code Interpreter in ChatGPT, but as a standalone Docker service.

It does **not** talk to OpenAI, OpenRouter, or your users. It only executes code. Your backend owns sessions, auth, and download URLs.

```
user  →  your app / LLM  →  this sandbox  →  Python kernel + /workspace
                              REST / MCP
```

## Why it exists

ChatGPT’s code interpreter is a long-lived Python process per chat:

- variables survive between turns (`x = 1` now, `print(x)` later)
- files live in a workspace the model can read and write
- the runtime cannot reach the public internet
- plots, spreadsheets, PDFs come back as artifacts

This repo is that runtime as an HTTP + MCP service. Point any agent at it (Cursor, Claude, a custom chat backend) and you get the same behavior without giving the model a shell on your machine.

## What you get

- **Persistent session** — one Python worker per `sessionId` (`userId_chatId` is a typical choice). `exec` runs in shared globals.
- **Virtual cwd `/workspace`** — uploads under `/workspace/uploads/`, outputs written into `/workspace`.
- **No runtime package install.** Packages are baked into the image flavor; there is no `pip` in the jail.
- **REST** for backends that want a plain HTTP client.
- **MCP Streamable HTTP** at `/mcp` for agents that speak MCP.
- **Harvest, then delete** — workspace is a cache. Copy file bytes to your object store, then `DELETE` the session (or let 15-minute idle TTL wipe it).

One container = one backend. Do not share an instance across untrusted services.

## Image flavors

Published to `ghcr.io/brofrong/python-mcp-sandbox`. Sandbox libraries are unpinned (`latest` on PyPI at build time). There is no `pip` inside the jail — pick the flavor that matches what the model is allowed to import.

| Tag | Sandbox libraries | Typical use |
| --- | --- | --- |
| `zero` | none (Python stdlib only) | smallest image, no data-science stack |
| `small` | openpyxl, python-docx, reportlab, python-pptx, pandas, pypandoc, numpy, matplotlib, PyMuPDF, aspose-slides, pillow | default; also tagged `latest` |
| `gpt` | ChatGPT-style scientific stack (pandas, scipy, sklearn, torch **CPU**, jax, opencv, spacy, geo, audio, CAD, …) | amd64 only; much larger |

```bash
docker build -t python-mcp-sandbox:small --build-arg FLAVOR=small .
docker build -t python-mcp-sandbox:zero --build-arg FLAVOR=zero .
docker build -t python-mcp-sandbox:gpt --build-arg FLAVOR=gpt .
```

`gpt` needs extra RAM for PyTorch/JAX (compose: `SANDBOX_MEM_LIMIT=8g`). Compose flavor: `SANDBOX_FLAVOR=gpt`.

## Quick start

```bash
docker build -t python-mcp-sandbox:small --build-arg FLAVOR=small .
docker run -d --name sandbox \
  --user 1000:1000 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --pids-limit 256 \
  --memory 4g \
  --cpus 2.0 \
  --ulimit core=0 \
  --ulimit nofile=1024 \
  --tmpfs /tmp:size=64M,mode=1777,nosuid,nodev,noexec \
  --tmpfs /home/sandbox:size=16M,uid=1000,gid=1000,mode=0755,nosuid,nodev \
  -p 127.0.0.1:8090:8090 \
  -e SANDBOX_SECRET=change-me \
  -v sandbox-data:/data \
  python-mcp-sandbox:small
```

Do not pass `--init`. PID 1 must not keep `SANDBOX_SECRET` in its environment.

The process **will not start** without `SANDBOX_SECRET`.

```bash
# healthcheck is public
curl http://localhost:8090/health

# run Python in a session
curl -s -X POST http://localhost:8090/v1/sessions/demo/execute \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"code":"print(2 + 2)"}'
```

Locally, without Docker (`requirements.txt` = server + `small` libraries):

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SANDBOX_SECRET=change-me
export SANDBOX_DATA=./data
PYTHONPATH=src uvicorn sandbox.main:app --host 127.0.0.1 --port 8090
```

Server-only (stdlib sandbox, like `zero`): `pip install -r requirements-server.txt`.

## Typical backend loop

1. Choose `sessionId` yourself. Never let the browser or the model pick it.
2. `PUT` user uploads into `uploads/...`.
3. `POST /execute` with the model’s Python.
4. For each item in `files`, `GET` the bytes and store them in **your** blob store / CDN.
5. Return stdout + your public URLs to the model. Never expose the sandbox URL or the Bearer secret.
6. `DELETE` the session when the chat is done (or let idle TTL reap it).

Idle TTL is 15 minutes from the last PUT or execute. GET / list do not extend it. If the kernel or workspace was reaped, `PUT` previously harvested files back, then execute again. RAM variables are not restored.

## HTTP API

All `/v1/*` routes require `Authorization: Bearer $SANDBOX_SECRET`. `GET /health` does not.

| Method | Path | Body / response |
| --- | --- | --- |
| `GET` | `/health` | `{ "ok": true }` |
| `PUT` | `/v1/sessions/{id}/files/{path}` | raw bytes → `{ path, size, mime }` |
| `GET` | `/v1/sessions/{id}/files/{path}` | bytes + `Content-Type` |
| `POST` | `/v1/sessions/{id}/execute` | `{ "code", "timeoutMs"?, "waitMs"? }` → `{ status, runId, elapsedMs, exitCode, stdout, stderr, timedOut, errorCode, kernelRestarted, files }` |
| `GET` | `/v1/sessions/{id}/runs/{runId}?waitMs=` | same body as execute; `waitMs` long-polls up to 120s |
| `DELETE` | `/v1/sessions/{id}/runs/{runId}` | stop the run; result has `errorCode: "cancelled"` |
| `GET` | `/v1/sessions/{id}` | `{ files, alive, activeRunId }` |
| `DELETE` | `/v1/sessions/{id}` | kill kernel + wipe workspace |

- `sessionId`: `[A-Za-z0-9._-]{1,200}`
- `path`: relative, no `..`, no absolute paths
- `files` after execute: only files created or changed by **this** run (`__pycache__` skipped)
- `.docx/.xlsx/.pptx/.odt/.ods/.odp/.epub/.zip` entries in `files` carry `valid`: `false` means a broken zip container (for example, the code crashed mid-save). Do not ship those.
- Code is not passed through a shell

### Long runs

A run lives in the server, not in the HTTP request. Closing the request does not stop it.

- `waitMs` omitted or `0`: the request waits for the whole run (old behaviour).
- `waitMs > 0`: if the run finishes in time, you get the normal result with `status: "done"`. Otherwise you get `{ status: "running", runId, elapsedMs }` and the code keeps running. Poll `GET /runs/{runId}?waitMs=20000` until `status` is not `running`, then harvest `files`.
- `status`: `running` | `done` | `failed`. `done` includes user errors (`exitCode != 0`) and `timeoutMs` expiry (`timedOut: true`, `errorCode: "timeout"`). `failed` means the run did not finish normally: `errorCode` is `oom`, `kernel_crash` or `cancelled`.
- `kernelRestarted: true`: the kernel was restarted before this run (after a timeout, crash or cancel), so RAM variables from earlier runs are gone. Files stay.
- On `oom` (the run was SIGKILLed) the kernel keeps the variables from before that run.
- One active run per session. A second execute gets 409 `{ detail: { message, errorCode: "busy", runId } }`. File routes and `GET /v1/sessions/{id}` keep working while a run is active.
- Finished results are kept for `SANDBOX_RUN_RESULT_SECONDS` (15 min) and the last 8 per session. After that `GET /runs/{runId}` is 404 `errorCode: "unknown_run"`.
- Sessions with an active run are never reaped or evicted. If every kernel slot is busy, a new session gets 503 `errorCode: "busy"`.
- `DELETE /v1/sessions/{id}` cancels the active run.

Example — upload a CSV, plot it, download the PNG:

```bash
curl -X PUT http://localhost:8090/v1/sessions/chat1/files/uploads/data.csv \
  -H "Authorization: Bearer change-me" \
  --data-binary @data.csv

curl -s -X POST http://localhost:8090/v1/sessions/chat1/execute \
  -H "Authorization: Bearer change-me" \
  -H "Content-Type: application/json" \
  -d '{"code":"import pandas as pd\nimport matplotlib.pyplot as plt\ndf = pd.read_csv(\"uploads/data.csv\")\nprint(df.head())\ndf.plot()\nplt.savefig(\"/workspace/chart.png\")\n"}'

curl -O http://localhost:8090/v1/sessions/chat1/files/chart.png \
  -H "Authorization: Bearer change-me"
```

## MCP

Same process, same secret, same sessions:

```
http://localhost:8090/mcp
Authorization: Bearer $SANDBOX_SECRET
```

| Tool | Role |
| --- | --- |
| `execute` | run Python in a persistent kernel (`wait_ms` as in [Long runs](#long-runs)) |
| `execute_status` | backend only: poll a run by `run_id` (`wait_ms` up to 120s) |
| `cancel_run` | backend only: stop a run |
| `write_file` | put bytes into the workspace (`utf-8` or `base64`) |
| `read_file` | harvest bytes (`base64` by default) |
| `list_files` | workspace listing + whether the kernel is alive |
| `delete_session` | kill kernel and wipe disk |

`session_id` is an argument on every tool — it is the sandbox session, not the MCP protocol session. A backend that talks MCP should inject `session_id` itself and expose only `execute({ code })` to the model.

While `execute` waits, the server sends a progress notification every 10s if the client passed a `progressToken`. The streamable HTTP stream also pings every 15s.

## Preinstalled libraries

There is no `pip` inside the jail. What user code can import depends on the image flavor.

### `zero`

CPython stdlib only.

### `small` (default / `latest`)

| Format / job | Package | Import |
| --- | --- | --- |
| Excel | openpyxl | `import openpyxl` |
| Word | python-docx | `import docx` |
| PDF (write) | reportlab | `from reportlab.pdfgen import canvas` |
| PDF (read / render / to images) | PyMuPDF | `import pymupdf` |
| PowerPoint (edit) | python-pptx | `from pptx import Presentation` |
| PowerPoint (convert / render) | aspose-slides | `import aspose.slides` |
| Images (convert / resize) | pillow | `from PIL import Image` |
| CSV / tables | pandas | `import pandas as pd` |
| Markdown / text | pypandoc (+ system pandoc) | `import pypandoc` |
| Plots / arrays | matplotlib, numpy | `import matplotlib.pyplot as plt`, `import numpy as np` |

`aspose-slides` runs in evaluation mode without a license (watermark / slide limits). Mount a license at runtime; do not bake it into the image.

### `gpt`

ChatGPT Code Interpreter–style stack from `requirements-gpt.txt` (latest compatible versions at build). Highlights: numpy/pandas/scipy, sklearn, matplotlib/seaborn/plotly, pillow/opencv, torch CPU + jax, keras, spacy/nltk, geopandas, librosa, PyMuPDF/pdfplumber, cadquery, rdkit, and the usual office libraries.

Omitted from the ChatGPT freeze: CUDA wheels, Jupyter, GUI automation, Playwright, OpenAI-internal packages, pytest/APM. Torch is the official CPU build.

After changing `requirements-*.txt`, rebuild the matching flavor.

## Limits

| Limit | Default |
| --- | --- |
| Execute timeout | 30s (max 300s) |
| Status long-poll | max 120s |
| Finished run results | 15 min, last 8 per session |
| Code size | 200_000 characters |
| Captured stdout / stderr | ~1 MB |
| Single file | 20 MB |
| Workspace | ~200 MB |
| Concurrent kernels | 32 |
| Idle kernel | 15 min |
| Idle workspace | 15 min |

Tune with env vars:

| Variable | Default |
| --- | --- |
| `SANDBOX_SECRET` | required |
| `SANDBOX_DATA` | `/data` |
| `SANDBOX_MAX_KERNELS` | `32` |
| `SANDBOX_IDLE_KERNEL_SECONDS` | `900` |
| `SANDBOX_IDLE_WORKSPACE_SECONDS` | `900` |
| `SANDBOX_MAX_WORKSPACE_BYTES` | `209715200` |
| `SANDBOX_MAX_TIMEOUT_MS` | `300000` |
| `SANDBOX_RUN_RESULT_SECONDS` | `900` |

## Security

This is a **code jail for a trusted backend**, not a multi-tenant public interpreter.

- Keep the port on a private network. Do not put it on a public reverse proxy.
- Only the backend should hold `SANDBOX_SECRET`.
- User code can burn CPU and disk up to the Docker quotas, and can make outbound network requests.
- On Linux the kernel process is Landlocked to its own workspace. It cannot read other sessions or other processes' `/proc/<pid>/environ`.
- Do not pass `--init` / `init: true`. That leaves `SANDBOX_SECRET` in PID 1.
- Do not mount `docker.sock`. Do not execute code through a shell.
- One container per backend. Do not share it across untrusted apps.

## Tests

```bash
PYTHONPATH=src python -m unittest tests.test_api
```

## Prompt for an integrating backend

Copy this into another chat if you want an LLM to write the HTTP client (your backend calls the sandbox; the model never does).

````markdown
You are integrating a backend with an existing Docker Python sandbox. The sandbox is a standalone HTTP service. Do not put any LLM API key in the sandbox. The model must only call a tool on OUR backend; OUR backend calls the sandbox.

## Deploy

- Image: `docker build -t python-mcp-sandbox:small --build-arg FLAVOR=small .` (or pull `ghcr.io/brofrong/python-mcp-sandbox:small`; tags `zero` / `small` / `gpt`, `latest` = `small`)
- Run one container PER backend:

```bash
docker run -d --name sandbox \
  --user 1000:1000 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --pids-limit 256 \
  --memory 4g \
  --cpus 2.0 \
  --ulimit core=0 \
  --ulimit nofile=1024 \
  --tmpfs /tmp:size=64M,mode=1777,nosuid,nodev,noexec \
  --tmpfs /home/sandbox:size=16M,uid=1000,gid=1000,mode=0755,nosuid,nodev \
  -p 127.0.0.1:8090:8090 \
  -e SANDBOX_SECRET=<long random secret> \
  -v sandbox-data:/data \
  python-mcp-sandbox:small
```

Do not pass `--init`.

- Local: `SANDBOX_URL=http://localhost:8090`. In compose/k8s: `SANDBOX_URL=http://sandbox:8090`.
- Process refuses to start without `SANDBOX_SECRET`.
- `GET /health` has no auth. Everything under `/v1` and `/mcp` requires `Authorization: Bearer $SANDBOX_SECRET`.

## Session model

- Opaque `sessionId` chosen by the backend, regex `^[A-Za-z0-9._-]{1,200}$`. Typical: `{userId}_{chatId}`. The client must NEVER pick sessionId.
- One long-lived Python worker per sessionId: `exec` in shared globals, so variables and files persist between turns (ChatGPT-style).
- Python code should use `/workspace` (session cwd). Uploads go to `/workspace/uploads/`. Write outputs to `/workspace`.
- Workspace is a CACHE. After execute, GET file bytes, copy them to OUR object store, and give the user THAT url. Never give end users the sandbox URL or the Bearer secret. After harvest, DELETE the session (or rely on idle TTL: 15 minutes after the last PUT/execute; GET does not refresh it).
- If the kernel/workspace was reaped, rehydrate: PUT previous artifact bytes back, then execute again. RAM variables are not restored.

## HTTP contract

Base: `$SANDBOX_URL` (no trailing slash).

1. `PUT /v1/sessions/{sessionId}/files/{path}` — raw body = file bytes. Relative path only. 200 `{ path, size, mime }`. 413 if file > 20MB or workspace > ~200MB.
2. `POST /v1/sessions/{sessionId}/execute` — JSON `{ "code", "timeoutMs"?, "waitMs"? }` (timeout default 30000, max 300000). 200 `{ status, runId, elapsedMs, exitCode, stdout, stderr, timedOut, errorCode, kernelRestarted, files: [{ path, size, mime, valid? }] }`. `files` = created/changed by THIS run. Paths are relative (`report.xlsx`, not `/workspace/report.xlsx`). Skip files with `valid: false` (broken Office/zip).
   - `waitMs` = how long THIS request waits (our N, e.g. 20000). If the run is not done by then: 200 `{ status: "running", runId, elapsedMs }`; the code keeps running. `waitMs` omitted = wait for the whole run.
   - `status`: `done` (finished; may have `exitCode != 0` or `timedOut: true`) or `failed` (`errorCode`: `oom` | `kernel_crash` | `cancelled`).
   - `kernelRestarted: true` = RAM variables from earlier runs are gone.
   - 409 `{ detail: { message, errorCode: "busy", runId } }` if the session already has a running run.
3. `GET /v1/sessions/{sessionId}/runs/{runId}?waitMs=20000` — same body as execute. Long-polls up to `waitMs` (max 120000). 404 `errorCode: "unknown_run"` after the result expires (15 min).
4. `DELETE /v1/sessions/{sessionId}/runs/{runId}` — stop a run.
5. `GET /v1/sessions/{sessionId}/files/{path}` — raw bytes.
6. `GET /v1/sessions/{sessionId}` → `{ files, alive, activeRunId }`.
7. `DELETE /v1/sessions/{sessionId}` → cancel the run, kill kernel, wipe workspace.

MCP is the same service at `$SANDBOX_URL/mcp`. Tools: `execute` (+ `wait_ms`), `execute_status`, `cancel_run`, `write_file`, `read_file`, `list_files`, `delete_session`. Each tool takes `session_id`. This backend injects `session_id`; the model only sees `execute` with `{ "code": string }`. `execute_status` and `cancel_run` are for the backend only.

Files enter the sandbox via PUT / `write_file` from the backend. There is no `pip`; extra packages are not installable at runtime.

## Tool the model sees

`execute` with `{ "code": string }`:

- cwd is `/workspace`; uploads are `/workspace/uploads/`
- write results into `/workspace`; they come back as download URLs from OUR backend
- installed packages depend on the image flavor (`zero` = stdlib; `small` = openpyxl, python-docx, reportlab, python-pptx, pandas, pypandoc, matplotlib, numpy, PyMuPDF, aspose-slides, pillow; `gpt` = ChatGPT-style scientific stack including scipy/sklearn/torch CPU)
- do not import anything else; there is no pip

Backend loop: rehydrate files if needed → POST execute with `waitMs` → if `done`, GET each new file into OUR blob store → return stdout/stderr/exitCode plus `{ name, url, path, mime, size }` → persist those URLs on the chat message. If `running`, tell the model the file will arrive as a separate message, then poll `GET /runs/{runId}` in a background job and post the files when it is done.

## Do not

- Let the model or the mobile app talk to the sandbox.
- Treat sandbox `files[].path` as a user-facing URL.
- Share one container across backends.
- Execute shell, install packages at runtime, or fetch URLs from Python.
````
