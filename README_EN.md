<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

### Let the unseen surface.

**Storyboard, generate media, and edit the final cut on one canvas.**

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

[简体中文](./README.md) · **English** · [Creator guide (ZH)](./docs/USER_GUIDE.md) · [Changelog (ZH)](./docs/CHANGELOG.md) · [Run locally](#run-locally)

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen workspace with storyboard, image, and video nodes on the canvas and a director chat panel on the right" />

</div>

Lumen is a self-hosted workspace for making images, videos, and audio. Ask the director agent to break a story into shots, or start with a photo or recording and connect nodes yourself. Scripts, references, generated versions, and timeline projects stay on the canvas so you can revisit a single shot.

## Try one shot

If you already have an account, add a personal API key in the model provider section of Settings. Start with a chat model and add image, video, or audio providers as needed. For a fresh installation, [run Lumen locally](#run-locally).

> Plan a 15-second vertical film about a flower shop that opens at night. Write three shots, each with a framing choice, camera move, duration, and ambient sound. Give me just the storyboard and wait for me to choose a shot before generating images.

1. Enter the prompt on the home page. Type `#` to choose a style or format. On the canvas, type `@` to reference a product photo, character, or another node.
2. Set the canvas to `9:16` and describe the colors and lighting. Keep the default confirmation mode, select one shot, and check the model, dimensions, and estimated cost.
3. Drag from the `+` port of your chosen keyframe to a video node. Pick a first-frame or reference slot supported by the model. Open Timeline Studio to edit pacing, narration, and subtitles, then export an MP4.

The [creator guide (Chinese)](./docs/USER_GUIDE.md) covers local edits, running a group of connected shots, resolving save conflicts, and checking an unconfirmed submission.

## Workspace

| Goal | Tools |
| --- | --- |
| Carry a look across shots | Set the aspect ratio, lighting, and camera direction on the canvas. Reuse character and voice references, or extract a style card from reference images. |
| Explore variations | Mark a region on an image. Crop, extend, repaint, cut out, or relight it in Image Studio. Switch versions to compare results. |
| Rework existing media | Break down a video into shots, capture frames, or trim clips. Adjust speed, pitch, and loudness or extract subtitles in Audio Studio. |
| Deliver a cut | Arrange video, dialogue, sound effects, music, and subtitles. Export an MP4, an SRT file, or a project bundle with FCPXML. |
| Review with a team | Organize projects in personal or team spaces and pin comments to the canvas. Review the contents before enabling a public read-only link. Turn it off when the review ends. |

### Models and costs

| Task | Examples of integrated model families |
| --- | --- |
| Chat and shot planning | DeepSeek, Doubao Seed |
| Image generation and editing | Seedream, Wan Image, Qwen Image, Z-Image |
| Video generation | Seedance, Kling, Hailuo, Wan |
| Speech, voice cloning, and music | Seed Audio, CosyVoice, Qwen TTS, Volcengine ICL, MiniMax Speech / Music |

Available models, reference slots, and output sizes depend on the provider account and node settings. Each team member brings their own keys (BYOK). In preferences, choose whether to confirm media generation first, let the agent prepare parameters for manual generation, or run automatically. Chat and analysis can still incur charges in manual mode.

**If a submission goes unconfirmed, check its status and the provider’s activity log before trying again.** Another click may start a new paid job. Stopping a local wait or undoing a canvas edit cannot recall a request the provider has already accepted. Use estimates and usage logs to reconcile charges with your provider’s bill.

### Integrations and usage

In Settings, open Connectors to configure a remote HTTP MCP service. Select the tools you need and decide whether writes require confirmation. Check usage at `#/audit`. Team and site-wide views depend on your role. Administrators can compare agent evaluations at `#/admin/evals`.

## Run locally

Docker Compose runs PostgreSQL 16 and Redis 7. The API, ARQ worker, and frontend run on your machine. Install Git, Python 3.12+, [uv](https://docs.astral.sh/uv/), Node.js, and npm. Node.js 24 matches CI.

### 1. Initialize a fresh installation

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
```

Edit `.env` in the repository root. Set `JWT_SECRET_KEY` to a long random secret and choose a separate initial password for `BOOTSTRAP_ADMIN_PASSWORD`. Keep existing configuration when upgrading. The example database and Redis addresses match the local Compose services.

```bash
docker compose up -d --wait
(cd backend && uv sync --locked && uv run --no-sync alembic upgrade head)
(cd frontend && npm ci)
```

### 2. Start three terminals

Start each terminal in the repository root. Keep all three processes running.

**Terminal 1 · API**

```bash
cd backend
uv run --no-sync uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

**Terminal 2 · Background jobs**

```bash
cd backend
uv run --no-sync arq app.workers.arq_worker.WorkerSettings
```

**Terminal 3 · Frontend**

```bash
cd frontend
npm run dev -- --host localhost
```

### 3. Check readiness and sign in

Open the [readiness endpoint](http://127.0.0.1:8000/api/v1/ready). Once `database`, `redis`, and `worker` all report `ok`, visit [Lumen](http://localhost:5173).

- With an empty users table and an initial password configured, sign in as `admin` and change the password when prompted. An explicitly empty value skips account creation. Changing this variable later cannot reset passwords or promote users.
- If the page loads but jobs stay queued, check terminal 2 and the readiness endpoint. The [liveness endpoint](http://127.0.0.1:8000/api/v1/health) can respond while the worker is offline.
- To stop, press `Ctrl+C` in each terminal and run `docker compose stop` in the repository root. Next time, run `docker compose up -d --wait` before starting the three processes.

## Upgrades and maintenance

**Before upgrading to `0015_detach_receipts`**, pause submissions, drain outstanding jobs, stop old workers, and back up the database and media. Run the worker, API, and frontend from the same revision after migration. Deleting a node now invalidates its manual generation requests while preserving their request IDs for deduplication throughout the retention period. See the [upgrade and rollback notes (ZH)](./docs/STABILITY.md#升级顺序).

| Resource | Contents |
| --- | --- |
| [Changelog (ZH)](./docs/CHANGELOG.md) | Changes, compatibility, and upgrade notes |
| [Configuration template](./.env.example) | Database, storage, model, and evaluation settings. Local storage is the default. TOS, OSS, and S3 use the `volcengine`, `oss`, and `s3` extras respectively. |
| [Architecture (ZH)](./docs/ARCHITECTURE.md) | Canvas state, agent orchestration, generation, and media processing |
| [Stability guide (ZH)](./docs/STABILITY.md) | Backups, recovery, shutdown, monitoring, and isolated tests |
| [Continuous integration](./.github/workflows/stability.yml) | Migrations, backend tests, frontend builds, and two-user browser tests |

<details>
<summary>How a generation request reaches the canvas</summary>

```mermaid
flowchart LR
    UI["React canvas"] -->|HTTP| API["FastAPI"]
    API -->|Reserve job| DB[("PostgreSQL")]
    API -->|Enqueue| Queue["Redis / ARQ"]
    Queue --> Worker["Worker"]
    Worker -->|Generate| Models["Model providers"]
    Worker -->|Save files| Storage["Media storage"]
    Worker -->|Commit output| DB
    Worker -->|Progress| Queue
    Queue -->|Events| API
    API -->|SSE| UI
```

The worker claims a manual job before generation. PostgreSQL records the output and the completed job together. The browser can check the original request after a lost response. For the model adapters and media pipelines, see [providers](./backend/app/providers/) and [services](./backend/app/services/).

</details>

<details>
<summary>Administration and evaluation commands</summary>

Run these in `backend/` to list administrators, validate evaluation files offline, and see the evaluation commands.

```bash
uv run --no-sync python -m app.cli admin list
uv run --no-sync python -m app.cli eval validate
uv run --no-sync python -m app.cli eval --help
```

For an existing account, `uv run --no-sync python -m app.cli admin grant USERNAME` grants administrator access. Replace `USERNAME` with the login name. Use `revoke` in place of `grant` to remove access.

</details>

---

## License & Brand Notice

The source code of this project is licensed under the **[Apache License 2.0](./LICENSE)**.

Pursuant to Section 6 (Trademarks) of the Apache License 2.0, this license does not grant rights to use the **Lumen** trade name, brand identity, or original logo designs (including `frontend/src/components/common/LumenLogo.tsx`, `frontend/public/favicon.svg`, and `docs/assets/logo-*.svg`), which remain copyrighted by the original author and may not be used to endorse or rebrand redistributed commercial derivatives without prior written permission.
