<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

### Let the unseen surface.

An **AI-Native Multimodal Infinite Canvas Studio** for short-film storyboarding, visual design, and spatial creative production.

[![Modalities](https://img.shields.io/badge/Modalities-Text_%C2%B7_Image_%C2%B7_Video_%C2%B7_Audio-9496FD?style=flat-square)](#multimodal-engine-matrix)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_%C2%B7_XYFlow_v12_%C2%B7_Tailwind_v4-6EAFFE?style=flat-square)](#system-architecture--engineering)
[![Backend](https://img.shields.io/badge/Backend-FastAPI_%C2%B7_PydanticAI_%C2%B7_ARQ-42CCA5?style=flat-square)](#system-architecture--engineering)
[![BYOK](https://img.shields.io/badge/Privacy-BYOK_Fernet_Isolation-FF6F78?style=flat-square)](#security--cost-guardrails)
[![License](https://img.shields.io/badge/License-Apache_2.0-111318?style=flat-square)](./LICENSE)

[**简体中文**](./README.md) · **English**

[**Why Lumen**](#why-lumen) · [**Experience**](#core-studio-experience) · [**Workflow**](#spatial-creative-workflow) · [**Architecture**](#system-architecture--engineering) · [**Engines**](#multimodal-engine-matrix) · [**Quick Start**](#quick-start-in-5-minutes)

<br />

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen Spatial AI Studio Preview" />

</div>

---

## Why Lumen?

Multimodal creation has long been split between two rigid interaction paradigms:

- **Linear chat threads obscure spatial narratives**: Storyboard scripts, reference frames, and shot revisions disappear into endless scrollbars, making cross-shot visual continuity fragile.
- **Traditional node graphs demand low-level plumbing**: Creators spend more energy wiring manual parameter cables than exploring visual storytelling.

**Lumen unifies a Spatial AI Director Agent with a tactile, multimodal infinite canvas**:

- **Full-graph perception & autonomous orchestration**: The right-docked Agent perceives both your spatial graph topology and generated visual frames—breaking down scripts, spawning shot nodes, wiring upstream references, grouping scenes, and running parallel generations in a single flow.
- **Direct tactile takeover at any granularity**: Steer globally in natural language, or step in at any moment—click any node to refine prompts, type `@` to anchor canvas nodes or `@Character` identity cards, draw in-canvas region boxes and arrows for localized edits, or polish frames inside the built-in Image, Video, and Audio Studios and Storyboard Rough-Cut Player.

---

## Core Studio Experience

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🎬 Spatial AI Director, Omnimedia Knowledge Engine & Character Continuity</h3>
      <p>An AI creative director that directly orchestrates your canvas graph (switchable between <code>DeepSeek</code> and <code>Doubao Seed Evolving</code> brains). Ships with <b>110 researched orthogonal Format/Medium × Cinema/Commercial/ACG/Fine-Art Style knowledge cards</b>, VLM extraction of private/team Brand VI & Lookbook style cards, non-intrusive composer style pills, dual-axis <code>ProductionBible</code> continuity, reusable <code>@Character</code> identity & cloned-voice anchoring, and personal MCP connectors.</p>
    </td>
    <td width="50%" valign="top">
      <h3>⚡ Native 4-Modality Nodes & DAG Parallelism</h3>
      <p>First-class <b>Text, Image, Video, and Audio</b> cards with 3-tier media quality routing (Balanced / Flagship HD / Fast Draft). Drag or paste multimodal references with wheel-zoomable lightbox inspection; wire edges for cross-modal context, and group nodes for <b>same-layer parallel, cross-layer topological DAG execution</b>.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🖊️ In-Canvas Region Markup (Circle-to-Agent)</h3>
      <p>Point-and-direct spatial editing. Box any area on the canvas, sketch motion or framing arrows, and attach text or voice instructions—Lumen automatically extracts localized image crops and binary inpaint masks for targeted Agent execution.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎞️ Built-In Studios & Storyboard Rough-Cut</h3>
      <p>Finish inside the browser: <b>Image Studio</b> delivers smart crop, mask inpainting, relighting, cutout, grid split, and 3D camera-angle synthesis; <b>Video & Audio Studios</b> support lossless trim, frame extraction, subtitle burn-in, retake/extend, and waveform fades; <b>Storyboard Player</b> offers continuous rough-cut playback, MP4 concat, and PDF shot sheets.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎙️ Low-Latency Streaming Voice Input</h3>
      <p>16kHz WebSocket streaming ASR (with automatic local browser speech fallback) integrated across the Agent Panel, persistent bottom task bar, node parameter consoles, and canvas markup toolbar.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🗂️ Dual-Space Collaboration, Style Library & Templates</h3>
      <p>Personal and Team workspaces with project folders, batch selection tools, custom cropped user avatars synced across live collaborator cursors and pinned review threads, granular edit-permission approvals, reusable <b>workflow templates</b>, <b>private/team Brand VI style cards</b>, and <b>multi-engine voice clones</b>.</p>
    </td>
  </tr>
</table>

---

## Spatial Creative Workflow

```mermaid
flowchart LR
    A["💡 Brief / Reference Media / Region Markup"] --> B["🧠 Lumen Spatial Agent"]
    B --> C["📝 Storyboard Script Node"]
    C --> D1["🖼️ First-Frame Concept (@Character)"]
    C --> D2["🖼️ Last-Frame Concept (@Character)"]
    D1 & D2 --> E["🎬 First-to-Last Frame Video"]
    E --> F["🎵 Expressive Voiceover + Auto Subtitles"]
    F --> G["🎞️ Studio Polish / Rough-Cut / Template & ZIP"]
```

1. **Ideate & Attach References**: Start from the landing composer or in-canvas task bar—drag or paste up to 6 reference images, videos, or audio clips (with smooth wheel-zoom lightbox preview), toggle live web search, and pick your media quality tier.
2. **Spatial Breakdown & Auto-Layout**: The Agent spawns script and shot cards, wires reference edges, organizes scene groups, and supports one-click `ELK` directed-graph layout.
3. **Cross-Modal Evolution**: Combine `@Character` dossiers and `@NodeTitle` mentions to drive smooth first-to-last-frame video transitions and expressive voiceovers paired with auto-aligned subtitle nodes.
4. **Studio Polish & Delivery**: Fine-tune details in the Image, Video, and Audio Studios, review continuous cuts in the Storyboard Rough-Cut Player, save reusable team templates, or export final MP4, PDF, and ZIP packages.

---

## System Architecture & Engineering

```mermaid
flowchart TB
    subgraph Client["Spatial Frontend Studio (React 19 · XYFlow v12 · Zustand + Zundo)"]
        UI["Landing Composer / Dual-Space Gallery / Infinite Canvas / Agent Panel / Creative Studios"]
    end

    subgraph API["FastAPI Async Gateway"]
        Boot["Single-Roundtrip Bootstrap & REST API"]
        SSE["Resumable Redis Streams SSE"]
        WS["16kHz Streaming ASR WebSocket"]
    end

    subgraph Runtime["Agent Orchestration & Distributed Workers"]
        Agent["PydanticAI Spatial Director (Constant 13-Tool KV-Cache Harness · Dual-Axis Knowledge Engine · 3-Tier Memory)"]
        Worker["ARQ Multimodal Worker (Redis Distributed Lease Locks · Orphan Self-Healing)"]
    end

    subgraph Infra["State Store & Multimodal Cloud Providers"]
        DB[("PostgreSQL 16 + Redis 7")]
        Models["DeepSeek · Volcengine Ark & Speech · Alibaba Bailian Wan / Qwen · MiniMax Hailuo · Kling"]
        Storage["Pluggable Object Storage (Local · Volcengine TOS · Aliyun OSS · S3 / R2)"]
    end

    UI <-->|"HTTP / Bootstrap"| Boot
    UI <-- "Last-Event-ID Delta Stream" --> SSE
    UI <-->|"PCM Audio Stream"| WS
    Boot & SSE --> Agent
    Agent <--> DB
    Agent -->|"Dispatch Generation & Studio Jobs"| Worker
    Worker <--> DB
    Worker --> Models
    Worker --> Storage
    Agent --> Models
```

- **Fast Canvas Entry & Deferred Bundle Architecture**: Gallery views query lightweight metadata (`include_graph=false`), while opening a canvas hydrates topology, chat history, active runtime snapshots, and character cards in a single `/bootstrap` roundtrip—paired with idle studio chunk prewarming and lazy-mounted studio modals.
- **KV-Prefix-Cache-Invariant Harness & Sub-Millisecond Dual-Axis Knowledge Engine**: A strictly constant system-prompt prefix and 13-tool signature—combined with dual-watermark (`120K / 160K`) progressive context compaction—maximizes LLM KV-cache hit rates; paired with a pre-indexed **24 Format/Medium × 86 Director/Anime/Short-Drama/Commercial/Fine-Art Style** knowledge base (`<0.6ms` dual-axis search), VLM Lookbook extraction, and zero-roundtrip Zone-4 style-pill blackboard injection.
- **Lossless Resumable Streaming & Self-Healing Jobs**: Unified SSE backed by Redis 7 Streams and `Last-Event-ID` cursor replay survives page reloads and network drops without losing events; ARQ workers coordinate via Redis lease locks with automatic orphaned-job recovery on restart.
- **Decoupled Topology & High-Frequency Runtime Stores**: Undoable graph state (Zustand + Zundo temporal history) is cleanly separated from high-frequency streaming deltas and node progress, sustaining 60fps canvas panning/zooming alongside clean `Ctrl/Cmd + Z` undo history.

---

## Multimodal Engine Matrix

| Capability | Engine | Highlights |
| :--- | :--- | :--- |
| **Multi-Brain Spatial Director** | `DeepSeek V4 Pro` / `DeepSeek Flash` · `Doubao Seed Evolving` | Full-canvas spatial planning, 110-card dual-axis director & art knowledge base, 3-tier memory, native multimodal review, personal MCP connectors, live web search |
| **Image Generation & Studio** | `Doubao Seedream 5.5 / 5.0 Pro` · `Wan 2.7 Image Pro` · `Qwen-Image 2.0 Pro` · `Z-Image Turbo` | Text-to-image, multi-ref identity fusion, bilingual poster typography, `1:1`–`21:9` aspect ratios, `1K / 2K / 4K`, mask inpainting, relighting, cutout, layer decomposition & 3D multi-angle |
| **Cinematic Video Generation** | `Doubao Seedance 2.6 / 2.5 / 2.0` · `Kling 4.5 / v3 / O1` · `Wan 3.0 / 2.2-S2V / HappyWan` · `MiniMax Hailuo H3 / 2.3` | Multi-ref video, image-to-video, **first-to-last frame transitions**, audio lip-sync (`S2V`), video retake/extend, native audio-video sync, `480P` draft & `1080P` master |
| **Voice, Cloning & Dictation** | `Seed Audio 1.5 / 1.0` · `Volcengine ICL 2.0` · `Qwen3-TTS-VC` · `CosyVoice v3` · `MiniMax Speech 2.8 / Music 3.0` · `SAUC 2.0` | 5–15s zero-shot voice cloning, multi-speaker expressive TTS (with auto-linked SRT subtitles), Foley SFX & vocal/instrumental BGM, lossless waveform trim/concat, 16kHz streaming ASR |
| **Script, Bible & Style Extraction** | `Doubao Seed 2.1 Pro` · `Qwen3.6 Plus` · `DeepSeek` | Script expansion & shot breakdown, dual-axis `ProductionBible` continuity, VLM Brand VI / Lookbook style DNA extraction, prompt polishing & multi-version Markdown diffing |

---

## Security & Cost Guardrails

- **Strict Per-User Key Isolation (BYOK)**: Each user configures personal DeepSeek, Volcengine, Alibaba Bailian, MiniMax, and Kling API keys (plus personal remote MCP connector tokens) under **Settings → Model Providers**. Credentials are encrypted at rest via Fernet symmetric encryption and isolated strictly per requester across both personal and team canvases.
- **Full-Stack Usage Audit & 3-Scope Cost Center (`#/audit`)**: Captures every LLM turn, thread compaction, VLM perception, image, video, audio, ASR, and web search invocation with **post-completion exact billing** from vendor `usage` meters, third-party `vendor_task_id` / `vendor_request_id` reconciliation, and CSV export. Strictly isolated at the API layer across **Personal**, **Team Owner** (team space only, member client IPs masked), and **Global Superadmin** (all users & client IP forensics).
- **Default Superadmin Bootstrap & Mandatory First-Login Password Change**: Only on a completely empty database (`users` table empty) does Lumen automatically bootstrap superadmin `admin` with default password `admin` (overrideable via `BOOTSTRAP_ADMIN_PASSWORD` in `.env`) and `must_change_password=True`. All business APIs enforce a `403 PASSWORD_CHANGE_REQUIRED` hard gate until the user sets a new ≥ 6 non-whitespace character password; non-empty databases never auto-recreate or re-promote `admin`. Changing a password immediately invalidates older JWTs, and all users can update passwords anytime in **Settings → Profile**.
- **Transparent Budgets & Human-in-the-Loop Approvals**: Live context-window meter, KV-cache hit ratio, and per-run cost estimation. In **Smart Approval** mode, high-cost batch generations and destructive edits pause automatically for explicit user confirmation before execution.
- **Atomic Per-Turn Changeset Rollback**: Every Agent turn records a full graph transaction snapshot, allowing one-click non-destructive rollback with manual-edit conflict detection.
- **Agent Evals & Spec Governance Center (`#/admin/evals`)**: Superadmin-only control plane for Agent quality governance. Captures immutable 4-surface Spec snapshots (prompts, skills including 110-card knowledge catalog fingerprints, tools, routing) with manual Changelogs and Unified Diffs; ships 69 golden YAML cases across 4 suites executed inside an isolated in-memory SQLite / Redis / Storage / Mock-Media sandbox with dual-layer L1 deterministic assertions + L2 anti-injection LLM-as-a-Judge grading; converts production audit logs into scrubbed regression cases, backed by superadmin-only isolated Eval Settings strictly separated from user BYOK keys.

---

## Quick Start in 5 Minutes

### Prerequisites

- **Docker & Docker Compose** (PostgreSQL 16 + Redis 7)
- **Python 3.12+** & [`uv`](https://docs.astral.sh/uv/)
- **Node.js 20+**

### 1. Start Infrastructure

```bash
git clone https://github.com/zhangkaixuan01/Lumen.git
cd Lumen
cp .env.example .env
docker compose up -d
```

### 2. Start Backend API & Async Worker

```bash
cd backend
uv sync
uv run alembic upgrade head

# Terminal 1: Start FastAPI server (:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# Terminal 2: Start ARQ multimodal worker
uv run arq app.workers.arq_worker.WorkerSettings
```

### 3. Start Frontend Studio

```bash
cd frontend
npm install
npm run dev
```

Visit `http://localhost:5173` to sign in with the bootstrapped superadmin or register a new account:

- **Default Superadmin (fresh empty DB only)**: username `admin`, initial password `admin` (or `BOOTSTRAP_ADMIN_PASSWORD` from `.env`). On first sign-in, a mandatory password-change gate requires setting a new password (≥ 6 non-whitespace characters) before unlocking the workspace and Global Audit Center (top-right avatar menu → **Usage & Audit**).
- **Manage Superadmins & Agent Evals via CLI**:
  ```bash
  cd backend
  uv run python -m app.cli admin list               # List current superadmins
  uv run python -m app.cli admin grant <username>   # Grant superadmin role
  uv run python -m app.cli admin revoke <username>  # Revoke superadmin role (requires --force for the last active superadmin)
  uv run python -m app.cli eval validate | snapshot | sync-cases | run | compare | export-cases  # Validate, snapshot, sync, run, compare, or export Agent evals
  ```
- After signing in, open **Settings → Model Providers** via the top-right avatar menu to add your API keys and start creating (supports Light/Dark themes, self-service password change, and `简体中文` / `繁體中文` / `English`).

<details>
<summary><b>⚙️ Key Environment Variables (.env)</b></summary>

| Variable | Default / Example | Description |
| :--- | :--- | :--- |
| `JWT_SECRET_KEY` | `change-this-secret-...` | Replace with a random secret ≥ 32 chars in production (also derives the BYOK Fernet encryption key) |
| `BOOTSTRAP_ADMIN_PASSWORD` | `admin` | Initial password for auto-bootstrapped `admin` ONLY on completely empty DBs (forced change on first login; non-empty DBs never auto-recreate or re-promote) |
| `TRUSTED_PROXY_IPS` | *(Optional; comma-separated IP/CIDR)* | Additional trusted reverse-proxy IPs/CIDRs besides loopback (`127.0.0.1,::1`), e.g. `10.0.0.0/8`, for safe client IP extraction |
| `DATABASE_URL` | `postgresql+asyncpg://...` | Async PostgreSQL 16 connection string |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis 7 URL for Streams event bus, distributed leases, and ARQ job queue |
| `STORAGE_PROVIDER` | `local` | Object storage backend: `local` \| `tos` (Volcengine, supports >5MB presigned direct PUT) \| `oss` (Alibaba Cloud) \| `s3` (AWS / R2 / MinIO) |
| `DEEPSEEK_API_KEY` | *(Optional; CLI / health / tests only)* | Used only by server CLI scripts, health checks, and automated tests; **UI user runs strictly require personal BYOK keys configured under Settings → Model Providers** |
| `VOLCENGINE_ARK_API_KEY` | *(Optional; CLI / health / tests only)* | Used only by CLI/health/tests; UI users configure personal Volcengine Ark BYOK keys in Settings (Seedream / Seedance / Seed Audio 1.5) |
| `VOLCENGINE_SPEECH_API_KEY` | *(Optional; CLI / health / tests only)* | Used only by CLI/health/tests; UI users configure personal Speech BYOK keys in Settings (Seed Audio 1.0 / SAUC 2.0) |
| `DASHSCOPE_API_KEY` | *(Optional; CLI / health / tests only)* | Used only by CLI/health/tests; UI users configure personal Alibaba Bailian BYOK keys & workspace endpoint in Settings (HappyWan) |
| `EVAL_DEEPSEEK_API_KEY` / `EVAL_VOLCENGINE_ARK_API_KEY` / `EVAL_OPENAI_API_KEY` | *(Optional; dedicated eval fallback)* | Dedicated LLM API keys for Agent Evals (strictly isolated from user BYOK and general `.env` keys; overridden by encrypted admin DB Eval Settings) |
| `EVAL_OPENAI_BASE_URL` | *(Optional)* | Dedicated OpenAI-compatible base URL for Agent Evals (SSRF-validated before persistence and connectivity probes) |
| `EVAL_DEFAULT_CANDIDATE_MODEL` / `EVAL_DEFAULT_JUDGE_MODEL` | `deepseek:deepseek-flash` / `deepseek:deepseek-v4-pro` | Default candidate Agent model and L2 LLM Judge model (`<provider>:<model_id>`, restricted to `deepseek` / `volcengine` / `openai`) |
| `GIT_COMMIT_SHA` | *(Optional)* | Git commit SHA recorded on immutable Agent Spec snapshots in deployments without a `.git/` directory |

</details>

<details>
<summary><b>⌨️ Essential Canvas Keyboard Shortcuts</b></summary>

| Shortcut | Action |
| :--- | :--- |
| `Ctrl / Cmd + K` | Global node search & instant viewport focus |
| `@` / `/` | Mention canvas nodes, `@Character` cards, or invoke slash skills in any composer |
| `Space + Drag` | Temporary hand tool to pan across the infinite canvas |
| `Box-select multiple nodes` | Open floating multi-select bar (group, topological DAG run, align, or batch export) |
| `Ctrl / Cmd + Z` / `Shift + Z` | Lossless graph undo / redo |
| `?` | Open full keyboard shortcuts reference modal |

</details>

<details>
<summary><b>📂 Project Directory Structure</b></summary>

```text
Lumen/
├── docs/assets/             # Brand lockups & high-DPI vector studio showcase
├── frontend/src/
│   ├── api/                 # Domain-modular HTTP, Bootstrap & SSE clients
│   ├── config/              # Multimodal model specs, aspect ratios, quality tiers & thinking presets
│   ├── lib/                 # i18n (zh-CN/zh-TW/en), z-index layer ladder & idle studio chunk preloader
│   ├── components/
│   │   ├── ui/              # Cleanroom UI primitives (Button / Dialog / Controls / Tooltip / Toast)
│   │   ├── common/          # Top navigation, brand logo & lazy wheel-zoom lightbox (MediaLightboxModal)
│   │   ├── home/            # Silk-aurora landing page & multimodal prompt composer
│   │   ├── workspace/       # Personal/Team dual-space folders, batch selection & canvas gallery
│   │   ├── audit/           # 3-scope Usage & Audit Center (#/audit), trend chart, logs table & detail drawer
│   │   ├── evals/           # Superadmin Agent Evals & Spec Governance Center (#/admin/evals), Spec Diff, A/B compare & audit converter modal
│   │   ├── layout/          # Resizable 3-pane workspace shell (Left Nav + Canvas + Right Agent Panel)
│   │   ├── chat/            # Right-docked Agent Panel, approval cards, task board & voice ASR hook
│   │   ├── canvas/          # Infinite canvas, region markup, 4-modality nodes (nodes/shared) & studios
│   │   ├── overlays/        # Asset & Style Inspiration Library, VLM Style Extractor modal, character cards, comments, share & shortcuts
│   │   └── settings/        # Profile, password change, avatar cropper, preferences, 3-tier memory, MCP connectors & BYOK credentials
│   └── store/               # Undoable graph topology store & high-frequency runtime stream store
└── backend/
    ├── alembic/             # Database schema migrations
    └── app/
        ├── api/             # REST / Bootstrap / SSE / WebSocket routes & fine-grained RBAC dependencies
        ├── services/        # Runtime snapshot aggregator, orphan self-healing, voice cloning, private style library & VLM style extractor
        ├── agents/          # Spatial director prompts, constant 13-tool suite, 110-card knowledge engine (knowledge/), changesets & vision perception
        ├── evals/           # Immutable Spec snapshots, 69 golden YAML cases, isolated in-memory sandbox, L1+L2 graders & audit-to-case converter
        ├── orchestration/   # Distributed lease locks, stream throttler, HITL state machine & cross-vendor dialect direct node runner
        ├── providers/       # DeepSeek, Volcengine Ark/Speech, Alibaba Bailian, MiniMax Hailuo & Kling multimodal adapters
        └── storage/         # Local / TOS / OSS / S3 multi-cloud storage abstraction
```

</details>

---

## License & Brand Notice

The source code of this project is licensed under the **[Apache License 2.0](./LICENSE)**.

Pursuant to Section 6 (Trademarks) of the Apache License 2.0, this license does not grant rights to use the **Lumen** trade name, brand identity, or original logo designs (including `frontend/src/components/common/LumenLogo.tsx`, `frontend/public/favicon.svg`, and `docs/assets/logo-*.svg`), which remain copyrighted by the original author and may not be used to endorse or rebrand redistributed commercial derivatives without prior written permission.
