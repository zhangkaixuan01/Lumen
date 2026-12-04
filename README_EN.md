<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/logo-lockup-light.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./docs/assets/logo-lockup-dark.svg" />
  <img src="./docs/assets/logo-lockup-dark.svg" height="54" alt="Lumen" />
</picture>

<br />
<br />

**Describe a vision. Watch it unfold on an infinite canvas.**  
An **AI-Native Multimodal Infinite Canvas Studio** for short films, visual storytelling, and spatial creative production.

[![Modalities](https://img.shields.io/badge/Modalities-Text_%C2%B7_Image_%C2%B7_Video_%C2%B7_Audio-EE8A45?style=flat-square)](#multimodal-model-matrix)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_%C2%B7_XYFlow_%C2%B7_Tailwind_v4-38bdf8?style=flat-square)](#architecture--tech-stack)
[![Backend](https://img.shields.io/badge/Backend-FastAPI_%C2%B7_PydanticAI_%C2%B7_ARQ-818cf8?style=flat-square)](#architecture--tech-stack)
[![BYOK](https://img.shields.io/badge/Privacy-BYOK_Encrypted_Isolation-f59e0b?style=flat-square)](#security--cost-guardrails)
[![License](https://img.shields.io/badge/License-Apache_2.0-64748b?style=flat-square)](./LICENSE)

[**简体中文**](./README.md) · **English**

[**Why Lumen**](#why-lumen) · [**Workflow**](#from-one-prompt-to-final-cut) · [**Capabilities**](#multimodal-model-matrix) · [**Quick Start**](#quick-start-in-5-minutes)

<br />

<img src="./docs/assets/lumen-showcase.svg" width="100%" alt="Lumen Spatial AI Studio Preview" />

</div>

---

## Why Lumen?

Linear chat interfaces bury storyboards, reference frames, and revision history inside endless scrollbars, while traditional node-graph tools force creators to wire low-level parameters by hand.

**Lumen unifies a Spatial AI Director Agent with a tactile, multimodal infinite canvas**:

- **From a single sentence to a structured storyboard**: The right-docked Agent Panel perceives the entire spatial graph and visual assets on your canvas—breaking down scripts, spawning shot nodes, wiring upstream references, organizing groups, and executing parallel generations in one flow.
- **Direct manipulation at every step**: Double-click any node to refine prompts, type `@` to reference canvas nodes or `@Character` consistency cards, draw in-canvas region boxes and directional arrows for localized edits, or step into built-in Image, Video, and Audio Studios and the Storyboard Rough-Cut Player.

---

## Core Studio Experience

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🎬 Spatial AI Director & Character Consistency</h3>
      <p>More than a sidebar chat—an agent that directly orchestrates your canvas. Features 5-level adaptive thinking effort, live web search, visual self-review on generated frames, mid-run steering, atomic per-turn rollback, and reusable <code>@Character</code> reference cards for cross-shot identity consistency.</p>
    </td>
    <td width="50%" valign="top">
      <h3>⚡ Native 4-Modality Nodes & DAG Group Execution</h3>
      <p>First-class <b>Text, Image, Video, and Audio</b> nodes on a unified spatial graph. Connecting edges automatically injects cross-modal context; grouping nodes lets you run an entire storyboard pipeline with <b>same-layer parallelism and cross-layer topological ordering</b>.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🖊️ In-Canvas Region Markup & Visual Steering</h3>
      <p>Point, box, or draw directional arrows directly over any region of the canvas with text or voice notes. Lumen automatically extracts localized image crops and binary inpaint masks and dispatches them to the Agent for targeted editing.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎞️ Built-In Studios & Storyboard Rough-Cut</h3>
      <p>Edit without leaving the browser: <b>Image Studio</b> offers smart crop, mask inpainting, relighting, background cutout, grid split, and 3D camera-angle synthesis; <b>Video & Audio Studios</b> support lossless trim, frame extraction, subtitle burn-in, retake/extend, and waveform fades—plus a <b>Storyboard Player</b> for rough-cut playback, MP4 export, and PDF shot sheets.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🎙️ Low-Latency Streaming Voice Input</h3>
      <p>Integrated 16kHz WebSocket streaming ASR (with seamless browser speech fallback) across the Agent Panel, bottom command bar, node parameter consoles, and canvas markup bar.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🗂️ Team Workspaces, Review Pins & Templates</h3>
      <p>Personal and Team spaces with project folders, live collaborator cursors and spotlight follow, granular edit-permission approvals, pinned canvas review threads, reusable <b>workflow templates</b>, public read-only share links, and one-click batch ZIP export.</p>
    </td>
  </tr>
</table>

---

## From One Prompt to Final Cut

```mermaid
flowchart LR
    A["💡 Prompt / Region Markup"] --> B["🧠 Lumen Spatial Agent"]
    B --> C["📝 Storyboard Script Node"]
    C --> D1["🖼️ First-Frame Concept (@Character)"]
    C --> D2["🖼️ Last-Frame Concept (@Character)"]
    D1 & D2 --> E["🎬 First-to-Last Frame Video"]
    E --> F["🎵 Voiceover + Auto Subtitles"]
    F --> G["🎞️ Studio Polish / Rough-Cut / ZIP"]
```

1. **Ideate**: Enter your creative brief on the home landing page or canvas command bar (with optional live web search for visual and factual references).
2. **Orchestrate**: The Agent builds script and shot nodes, wires reference edges, groups related scenes, and auto-arranges layouts via `ELK`.
3. **Iterate**: Combine `@Character` cards and `@NodeTitle` mentions to drive first/last-frame video transitions and synchronized voiceovers with auto-generated subtitle nodes.
4. **Deliver**: Fine-tune assets in the built-in studios, preview continuous playback in the Storyboard Rough-Cut Player, save reusable workflow templates, or export final deliverables.

---

## Multimodal Model Matrix

| Capability | Engine | Highlights |
| :--- | :--- | :--- |
| **Spatial Director Agent** | `DeepSeek V4 Pro` / `DeepSeek Flash` | Spatial graph planning, 3-tier persistent memory, multimodal visual review, 5-level thinking effort, live web search |
| **Image Generation & Studio** | `Doubao Seedream` | Text-to-image, multi-image fusion, `1:1`–`21:9` aspect ratios, `1K/2K/4K` output, localized inpaint, relighting & multi-angle synthesis |
| **Cinematic Video Generation** | `Doubao Seedance` | Multi-ref video, image-to-video, **first-to-last frame transitions**, one-click last-frame continuation, native audio-video sync, `480P` draft & `1080P` master |
| **Voice, Music & Dictation** | `Seed Audio` · `SAUC 2.0` | Expressive TTS voiceover (with auto-linked SRT subtitle nodes), BGM/SFX generation, lossless waveform trim, 16kHz streaming ASR |
| **Script & Storyboard Writing** | `Doubao Seed 2.1` / `DeepSeek` | Script expansion, automated storyboard breakdown, prompt polishing, fullscreen rich Markdown editor & version diffing |

---

## Security & Cost Guardrails

- **Strict Per-User Key Isolation (BYOK)**: Each creator configures their own DeepSeek and Volcengine API keys under **Settings → Model Providers**. Credentials are encrypted at rest with Fernet symmetric encryption and strictly isolated per requester across personal and team workspaces.
- **Budget Awareness & Human-in-the-Loop Approvals**: Real-time context window meter, KV-cache hit tracking, and per-run cost estimation. In **Smart Approval** mode, high-cost batch generations and destructive actions pause for explicit user confirmation.
- **Atomic Per-Turn Rollback**: Every Agent run records a complete graph changeset snapshot, enabling one-click non-destructive rollback with manual-edit conflict detection.

---

## Quick Start in 5 Minutes

### Prerequisites
- **Docker & Docker Compose** (PostgreSQL 16 + Redis 7)
- **Python 3.12+** & [`uv`](https://docs.astral.sh/uv/)
- **Node.js 20+**

### 1. Start Infrastructure Services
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

# Start FastAPI server (:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# In a second terminal, start the ARQ multimodal worker
uv run arq app.workers.arq_worker.WorkerSettings
```

### 3. Start Frontend Studio
```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173` in your browser, create an account, and add your API keys via the top-right account menu (**Settings → Model Providers**) to start creating.

---

## Architecture & Tech Stack

- **Frontend Studio**: React 19 · TypeScript · Vite 6 · `@xyflow/react` v12 · Zustand 5 + Zundo (lossless temporal undo/redo) · Tailwind CSS v4 · On-demand `elkjs` auto-layout
- **Backend Orchestration**: Python 3.12 · FastAPI · PydanticAI 2.x (KV-prefix-cache-friendly 12-tool harness) · SQLAlchemy 2.0 Async · Alembic · PostgreSQL 16 · Redis 7 Streams (`Last-Event-ID` resumable SSE) · ARQ distributed lease queue
- **Pluggable Storage**: Built-in local storage (`local`) plus adapters for Volcengine `TOS`, Alibaba Cloud `OSS`, and S3-compatible object stores (`S3 / Cloudflare R2 / MinIO`)

<details>
<summary><b>📂 Project Directory Structure</b></summary>

```text
Lumen/
├── frontend/src/
│   ├── api/                 # Domain-modular HTTP & SSE clients
│   ├── config/              # Multimodal model specs, aspect ratios & thinking presets
│   ├── components/
│   │   ├── ui/              # Unified cleanroom UI primitives (Button / Dialog / Controls / Tooltip / Toast)
│   │   ├── home/            # Landing page & multimodal prompt composer
│   │   ├── workspace/       # Personal/Team project folders & canvas gallery
│   │   ├── layout/          # Resizable 3-pane workspace shell (Left Nav + Canvas + Right Agent Panel)
│   │   ├── chat/            # Right-docked Agent Panel, approval cards, task board & voice ASR hook
│   │   ├── canvas/          # Infinite canvas, region markup, 4-modality nodes (nodes/shared) & studios
│   │   ├── overlays/        # Asset library, character cards, review comments, search, share & shortcuts
│   │   └── settings/        # Preferences, 3-tier memory manager, budget guardrails & BYOK credentials
│   └── store/               # Undoable graph topology store & high-frequency runtime stream store
└── backend/
    ├── alembic/             # Database schema migrations
    └── app/
        ├── api/             # REST / SSE / WebSocket routes & fine-grained RBAC dependencies
        ├── services/        # Runtime snapshot aggregator & orphaned-job self-healing service
        ├── agents/          # Spatial director system prompts, 12-tool suite, graph changeset engine & vision perception
        ├── orchestration/   # Distributed lease locks, stream throttler, HITL state machine & direct node runner
        ├── providers/       # DeepSeek (/responses & Search) and Volcengine (Ark / Seed Audio) adapters
        └── storage/         # Local / TOS / OSS / S3 multi-cloud storage abstraction
```

</details>

---

## License & Brand Notice

The source code of this project is licensed under the **[Apache License 2.0](./LICENSE)**.

Pursuant to Section 6 (Trademarks) of the Apache License 2.0, this license does not grant rights to use the **Lumen** trade name, brand identity, or original logo designs (including `frontend/src/components/common/LumenLogo.tsx`, `frontend/public/favicon.svg`, and `docs/assets/logo-*.svg`), which remain copyrighted by the original author and may not be used to endorse or rebrand redistributed commercial derivatives without prior written permission.
