<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

# Let the unseen surface

**Built-in AI agent × AI-native canvas**<br />Create and edit images, audio and video in plain language.

[![Stability](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml/badge.svg)](https://github.com/zhangkaixuan01/Lumen/actions/workflows/stability.yml) [![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

[简体中文](./README.md) · **[Run locally](#run-locally)** · [Creator guide (ZH)](./docs/USER_GUIDE.md)

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Illustration of Lumen with script, image, audio and video nodes on the canvas and the agent’s task progress on the right." />

</div>

Lumen is an open-source creative studio you can host yourself. **You and the agent work on the same infinite canvas.** Give it a whole project or select a single node and ask for a change.

## Work with the agent

1. **Describe your goal.** Reference assets or characters with `@`, or mark a region, draw an arrow and leave a note. The agent uses those cues along with the connections between nodes and your canvas settings.
2. **Review the plan on the canvas.** The agent can break a task into connected nodes, choose available models and fill in prompts and settings. You can edit each node directly.
3. **Choose what runs.** By default, you review media generation requests first. Select the tasks you want to try. The agent calls tools in dependency order and puts the results on the canvas. Edit them yourself or assign a comment to the agent for another pass.

## Images, audio and video

- **Images** · Generate images from text or a reference. Crop, extend, repaint a region, remove the background or adjust lighting. Compare versions and download the original.
- **Audio** · Generate voiceovers, music and sound effects or import a recording. Trim it, change speed and pitch, adjust loudness, add fades and export the audio.
- **Video** · Generate video from text or keyframes, or import footage. Split scenes, capture frames and trim clips. Mix audio, add subtitles and export from a multitrack timeline.

Use `#` to choose a style and character cards to reuse a look or voice. Group related nodes and invite teammates to pin comments on the canvas. Review its contents before sharing a public read-only link.

<details>
<summary><strong>Models, API keys and costs</strong></summary>

| Task | Examples of integrated model families |
| --- | --- |
| Chat, writing and creative planning | DeepSeek, Doubao Seed |
| Image generation and editing | Seedream, Wan Image, Qwen Image, Z-Image |
| Speech, voice cloning, and music | Seed Audio, CosyVoice, Qwen TTS, Volcengine ICL, MiniMax Speech / Music |
| Video generation | Seedance, Kling, Hailuo, Wan |

Available models, reference slots, and output sizes depend on the provider account and node settings. Each team member brings their own keys (BYOK). In Preferences, choose **Ask first**, **Prepare only**, or **Auto-generate**. Chat and analysis can still incur charges with Prepare only.

**If a submission goes unconfirmed, check its status and the provider’s activity log before trying again.** Another click may start a new paid job. Stopping a local wait or undoing a canvas edit cannot recall a request the provider has already accepted. Use estimates and usage logs to reconcile charges with your provider’s bill.

</details>

<details>
<summary><strong>MCP tools, usage and agent evaluations</strong></summary>

In Settings, open Connectors to configure a remote HTTP MCP service. Select the tools you need and decide whether writes require confirmation. Check usage at `#/audit`. Team and site-wide views depend on your role. Administrators can compare agent evaluations at `#/admin/evals`.

</details>

## Run locally

Docker Compose runs PostgreSQL 16 and Redis 7. The API, ARQ worker, and frontend run on your machine. Install Git, Python 3.12+, [uv](https://docs.astral.sh/uv/), Node.js, and npm. Node.js 24 matches CI.

To try Lumen with your own files, see the [local Docker trial](#local-docker-trial).

### 1. Initialize a fresh installation

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git &&
cd Lumen &&
(cd backend && uv sync --locked && uv run --no-sync python -m scripts.lumen_check --local)
```

Initialize only a fresh installation. Choose an initial admin password of 6–128 characters in the terminal or pass `--skip-admin`. The tool generates a unique instance ID and secret. It stops if it finds an existing `.env` or data. For upgrades or restores keep the original file with its volumes. See [startup and release checks](docs/STABILITY.md#启动与发布检查).

```bash
(cd backend && uv run --no-sync python -m scripts.lumen_init) &&
docker compose up -d --wait &&
(cd backend && uv run --no-sync alembic upgrade head && uv run --no-sync python -m scripts.lumen_check) &&
(cd frontend && npm ci)
```

Before the services start, the worker heartbeat and build may be unknown. Resolve any `BLOCK` entries first. For multiple projects, moved checkouts and storage SDKs, see [local configuration](docs/STABILITY.md#本机开发与多实例).

### 2. Start three terminals

Start each terminal in the repository root. Keep all three processes running.

**Terminal 1 · API**

```bash
cd backend
uv run --no-sync python -m scripts.lumen_dev api
```

**Terminal 2 · Background jobs**

```bash
cd backend
uv run --no-sync python -m scripts.lumen_dev worker
```

**Terminal 3 · Frontend**

```bash
cd frontend
npm run dev
```

### 3. Check readiness and sign in

Open the [readiness endpoint](http://127.0.0.1:8000/api/v1/ready). Once `database`, `redis`, and `worker` all report `ok`, visit [Lumen](http://127.0.0.1:5173).

- With an empty users table and an initial password configured, sign in as `admin` and change the password when prompted. An explicitly empty value skips account creation. Changing this variable later cannot reset passwords or promote users.
- If the page loads but jobs stay queued, check terminal 2 and the readiness endpoint. The [liveness endpoint](http://127.0.0.1:8000/api/v1/health) can respond while the worker is offline.
- To stop, press `Ctrl+C` in each terminal and run `docker compose stop` in the repository root. Next time, run `docker compose start --wait` before starting the three processes.

For an older configuration, use the URL printed by Vite. For a second checkout, add `--project studio2 --web-port 15173 --api-port 18000 --postgres-port 15432 --redis-port 16379` to both the local check and initialization.

## Local Docker trial

Run from the source directory with local Docker, BuildKit, a recent Docker Compose with health checks and a POSIX shell. The first build needs network access. Python and Node.js run inside Docker.

```bash
./lumen-trial init studio 5181
```

Set the password when prompted. Once you see `Ready`, open [Lumen](http://127.0.0.1:5181), sign in as `admin` and change the initial password. Attach an image on the home page and import it directly to the canvas. Select it, crop or resize it and export a copy without a model key.

```bash
./lumen-trial list
./lumen-trial check studio
./lumen-trial stop studio
./lumen-trial up studio
```

Stopping preserves settings and work. Use the same name to reopen the same port even after moving the checkout. Choose a different name and free port for a second trial. This local-only setup uses Docker volumes. Run `./lumen-trial logs studio` for diagnostics. If a volume is missing, restore the original set before restarting.

## Get involved

If Lumen helps you create, **give it a star** or [share your workflow](https://github.com/zhangkaixuan01/Lumen/issues). When reporting a problem, include what you tried and what you expected. Remove API keys and private media from screenshots.

For code changes, start with the [architecture map (ZH)](./docs/ARCHITECTURE.md) and the [regression guide (ZH)](./docs/STABILITY.md). The [creator guide (ZH)](./docs/USER_GUIDE.md) covers editing, collaboration and troubleshooting.

## Upgrades and maintenance

**Before upgrading to `0018_stability_state`**, pause submissions, drain outstanding jobs, stop old workers, and back up the database and media. Run the worker, API, and frontend from the same revision after migration. Refresh open tabs before editing or approving requests. The migrations add canvas revisions, video polling metadata, evaluation snapshots and run failure timestamps. See the [upgrade and rollback notes (ZH)](./docs/STABILITY.md#升级顺序).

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
