<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

### From storyboard to final cut

Lumen is a self-hosted AI video studio with a director agent and a multitrack editor.

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

[简体中文](./README.md) · **[15-second demo](./examples/night-florist/README_EN.md)** · [Run locally](#run-locally)

[![The Lumen canvas shows the After Hours shot list and three connected frames. The close-up of the flower is selected.](./docs/assets/after-hours-canvas-en.jpg)](./examples/night-florist/README_EN.md)

</div>

**“Move closer in shot two. Keep the rain and the walk home.”**

Each shot lives on the infinite canvas alongside its script, references, generated takes and video clips. Select the second frame, circle the flower and ask the director agent for a tighter composition. Compare versions before taking your pick to the timeline.

## Cut a 15-second film

*After Hours* has three shots and three lines of dialogue. Change the last line from “For me. I made it through today.” to “She comes home tomorrow.” Watch how that changes the walk home.

[**Download the subtitled cut · MP4**](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-en.mp4) · [**Get the clips and follow the walkthrough →**](./examples/night-florist/README_EN.md)

- **No model key needed for this edit.** [Run Lumen](#run-locally), drop the three still-frame clips onto a blank canvas, open the timeline, paste the subtitles and export your cut.
- **Want to try the director agent?** Bring your own chat model key (BYOK) under 设置 → 模型服务 (Settings → Model providers). Open a new canvas and paste the prompt below. Chat uses your provider quota.

> Plan a 15-second vertical short. On the way home late at night, someone notices a flower shop with the lights still on. Tell the story in three shots without showing faces. Give each shot a framing, action, duration and sound cue. Stop at the shot list until I choose a frame to make.

Ready to try a frame? Connect an image model and ask, “Generate one keyframe for shot two only.” With the default confirmation setting, you can review the shot, model and estimated cost before generation.

[![Lumen's timeline with three clips, timed subtitles and a preview of the second shot.](./docs/assets/after-hours-timeline-en.jpg)](./examples/night-florist/README_EN.md)

## From a single shot to a finished cut

| Creative decision | How to make it in Lumen |
| --- | --- |
| Keep a character consistent across scenes | Attach appearance and voice references to a character card. Use `@` for characters or nodes and `#` for styles. Set lighting and aspect ratio on the canvas. |
| Change one detail in a frame | Mark a region, then crop, extend, repaint, cut out or relight it in Image Studio. Compare versions and lock the one you want to keep. |
| Turn a keyframe into a video | Drag from the `+` port to a video node. Choose a first frame or reference, then check the model, settings and estimated cost. Group shots to run them in dependency order. |
| Work with existing footage | Upload video to break it into shots, capture frames or trim it. Adjust pitch, speed and loudness or extract subtitles from audio. |
| Review and deliver | Pin comments on a team canvas or review its contents before turning on a public read-only link. Export MP4, SRT or a project bundle with FCPXML and media. |

<details>
<summary><strong>Models, API keys and costs</strong></summary>

| Task | Examples of integrated model families |
| --- | --- |
| Chat and shot planning | DeepSeek, Doubao Seed |
| Image generation and editing | Seedream, Wan Image, Qwen Image, Z-Image |
| Video generation | Seedance, Kling, Hailuo, Wan |
| Speech, voice cloning, and music | Seed Audio, CosyVoice, Qwen TTS, Volcengine ICL, MiniMax Speech / Music |

Available models, reference slots, and output sizes depend on the provider account and node settings. Each team member brings their own keys (BYOK). In preferences, choose whether to confirm media generation first, let the agent prepare parameters for manual generation, or run automatically. Chat and analysis can still incur charges in manual mode.

**If a submission goes unconfirmed, check its status and the provider’s activity log before trying again.** Another click may start a new paid job. Stopping a local wait or undoing a canvas edit cannot recall a request the provider has already accepted. Use estimates and usage logs to reconcile charges with your provider’s bill.

</details>

<details>
<summary><strong>MCP tools, usage and agent evaluations</strong></summary>

In Settings, open Connectors to configure a remote HTTP MCP service. Select the tools you need and decide whether writes require confirmation. Check usage at `#/audit`. Team and site-wide views depend on your role. Administrators can compare agent evaluations at `#/admin/evals`.

</details>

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

## Get involved

**Star Lumen** to find it again for your next film. After trying the example, [share your workflow or report a problem](https://github.com/zhangkaixuan01/Lumen/issues). Include what you tried and what you expected. Remove API keys and private media from screenshots.

For code changes, start with the [architecture map (ZH)](./docs/ARCHITECTURE.md) and the [regression guide (ZH)](./docs/STABILITY.md). The [creator guide (ZH)](./docs/USER_GUIDE.md) covers editing, collaboration and troubleshooting.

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
