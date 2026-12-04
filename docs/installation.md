# Installation Guide

This guide covers everything you need to get Pernix running, from system requirements through your first successful session.

---

## Requirements

| Requirement | Notes |
|---|---|
| **Python 3.11 or newer** | Required. Python 3.12 recommended. |
| **git** | For cloning the repository. |
| **openssl** | Only needed in network mode for TLS certificate generation. Usually pre-installed on Linux/macOS. |
| **Ollama** | Strongly recommended for local model inference. Free, runs entirely offline. Install from [ollama.ai](https://ollama.ai). |

**Optional API keys** (the system works without them, with reduced capability):

| Key | Purpose |
|---|---|
| `OPENROUTER_API_KEY` | Access to cloud models (GPT-4o, Claude, Gemini, etc.) via [openrouter.ai](https://openrouter.ai) |
| `TAVILY_API_KEY` | Web search via [tavily.com](https://tavily.com). Required for the `search_web` tool. |

---

## Step-by-Step Setup

### 1. Clone the Repository

```bash
git clone https://github.com/calvincs/Pernix.git
cd Pernix
```

### 2. Create a Virtual Environment

Pernix requires its own isolated Python environment. **Do not install packages into your system Python.**

```bash
python3 -m venv .venv
```

### 3. Activate the Virtual Environment

```bash
# Linux / macOS
source .venv/bin/activate

# Windows (PowerShell)
.venv\Scripts\Activate.ps1
```

You should see `(.venv)` in your shell prompt. All `pip install` commands below assume the venv is active.

### 4. Install Dependencies

```bash
pip install -r requirements.txt
```

### 5. Configure Environment Variables

Copy the example file and edit it:

```bash
cp .env.example .env
```

Open `.env` in a text editor. The available variables are:

```env
# Tavily web search API (primary search provider)
TAVILY_API_KEY=tvly-...

# OpenRouter cloud LLM provider
OPENROUTER_API_KEY=sk-or-v1-...

# OpenRouter models to make available (comma-separated)
# Only these models will appear in the model list
OPENROUTER_MODELS=anthropic/claude-sonnet-4.6,anthropic/claude-haiku-4.5,x-ai/grok-4.1-fast
```

All three variables are optional — Pernix starts without any of them. Without an OpenRouter key you can still use Ollama models. Without a Tavily key, the `search_web` tool is unavailable.

### 6. Start Pernix

```bash
python run.py
```

You should see output like:

```
Pernix → http://127.0.0.1:8090
```

### 7. Open the UI

Navigate to **http://localhost:8090** in your browser. The web UI will load.

### 8. Configure Your First Model

Before you can have a conversation, you need to tell Pernix which model to use:

1. Click **Settings** in the status bar at the bottom of the window — the cog next to **Explorer**
2. Set **`llm_model`** to a model you have available:
   - For Ollama: the name of a model you've already pulled (e.g. `qwen3:32b`, `qwen2.5-coder:32b`, or `qwen3:8b` if you have less VRAM). Older models like Llama 3.2 work but tend to be weaker at tool use and multi-step reasoning — agentic workloads do much better on current Qwen 3.x or comparable frontier-tier local models
   - For OpenRouter: the full model ID (e.g. `anthropic/claude-sonnet-4.6`, `x-ai/grok-4.1-fast`, or any current frontier model from your account)
3. Set **`background_model`** — the fast/offline tier (scout planning, titles, memory work). A small, fast model works well (e.g. `qwen3:8b` locally, or `anthropic/claude-haiku-4.5` on OpenRouter). You can leave it empty to use the Primary model while getting started.
4. Click **Save**

> **Verify:** Navigate to `http://localhost:8090/api/health` — it should return `{"status": "healthy", ...}`.

> **Tip:** Open `http://localhost:8090/docs` in your browser. Pernix is built on FastAPI, so a live Swagger UI is auto-generated for every endpoint. ReDoc is also available at `/redoc`. These are the easiest way to explore what the API can do without reading [api.md](api.md) end to end.

---

## Optional Dependencies

None of these are required. Pernix detects which optional packages are available and adjusts its behavior accordingly.

### Playwright — JavaScript Browser Rendering

Enables the `browse_web` tool, which renders JavaScript-heavy pages using a headless Chromium browser.

`playwright` and `trafilatura` are already included in `requirements.txt` and installed by the standard `pip install -r requirements.txt` step. You only need to download the browser binary once:

```bash
playwright install chromium
```

Then enable in Settings: `browser_enabled = true`.

Without the browser binary, `browse_web` is unavailable. The `search_web` and `http_get` tools still work.

### ffmpeg — Audio Attachments and Video Previews

Ollama's audio-capable models (gemma4, nemotron3, …) only ingest WAV. When a user attaches `.mp3`, `.m4a`, `.ogg`, `.flac`, `.aac`, `.opus`, or `.webm`, Pernix transcodes it once at ingest into a `<filename>.wav` sidecar (16kHz mono PCM s16le — the format the encoder resamples to internally) and rewrites the chat reference to point at the sidecar. WAV uploads pass through untouched.

```bash
# Debian / Ubuntu
sudo apt install ffmpeg

# macOS
brew install ffmpeg
```

Without ffmpeg the original `.mp3` (or other non-WAV) attachment marker stays in place and the agent gets a hint telling it to install ffmpeg. Image, PDF, and `.wav` attachments are unaffected.

The Explorer also uses ffmpeg for video thumbnails and to make an H.264 copy of a video the browser cannot play. Without it, a video shows an icon instead of a thumbnail.

### tiktoken — Accurate Token Counting

Without tiktoken, Pernix estimates token counts using a character-based heuristic. The estimate is conservative and works fine in practice, but tiktoken gives exact counts for OpenAI-compatible tokenizers.

`tiktoken` is already pinned in `requirements.txt` and installed by the standard `pip install -r requirements.txt` step — no extra install needed.

### Tavily — Web Search

AI-powered web search with summaries alongside results. Requires an account at [tavily.com](https://tavily.com) (free tier available). Without a key, the `search_web` tool is unavailable.

```bash
# tavily-python is already in requirements.txt — just add the key:
# Add TAVILY_API_KEY=tvly-... to .env, or set it in Settings → Tools & safety → Web → Tavily API Key
```

### QR Code — LAN Access URL

Prints a QR code to the terminal when you run `python run.py --qr`, useful for scanning with a phone to get the LAN access URL.

`qrcode` is already in `requirements.txt` and installed by the standard step — no extra install needed.

---

## Startup Flags

```
python run.py                       Normal start (http://localhost:8090)
python run.py --rebuild             Wipe all state, start clean (see below)
python run.py --dangerous           Bypass dangerous-tool approval gate (see below)
python run.py --qr                  Print LAN access URL + QR code (network mode)
python run.py --port 9000           Override port (default: 8090)
python run.py --host 0.0.0.0        Override bind address
python run.py --server granian      Choose the HTTP server: auto (default) | granian | uvicorn
```

### `--server` — HTTP Server

`auto` (the default, also settable as `PERNIX_SERVER`) serves with **Granian**
whenever TLS is on, which is every network-mode install. Granian negotiates
HTTP/2, so all of a browser's tabs share one connection to Pernix. On plain
HTTP (a local install without TLS) `auto` still uses **uvicorn**, because
browsers only speak HTTP/2 over TLS.

**The uvicorn path is deprecated** and logs a warning saying so. It will be
removed in a future release, when Pernix serves every mode with Granian. Pass
`--server granian` to use Granian on plain HTTP now, or `--server uvicorn` to
keep uvicorn everywhere for the time being.

### `--rebuild` — Start Clean

Wipes all sessions, memory, and workspace data. The server will prompt you to type `yes` to confirm before doing anything.

**What gets deleted:**
- `data/sessions.db` — all session history and messages
- `data/memories/` — all memory files and the search index
- `data/workspace/` — all workspace files
- `data/logs/` — log files
- Internal registry and model preference caches

**What is preserved:**
- `data/settings.json` — your configuration
- `.env` — your API keys
- `data/skills/` — your installed skills
- `data/certs/` — your TLS certificates
- `data/agent/` — agent identity files (SOUL.md, RULES.md, SESSIONS.md). The birthdate header in SOUL.md is reset; user-authored content below it is preserved. To restore defaults, run `git checkout data/agent/`.

Use `--rebuild` when you want a completely fresh start or are troubleshooting state corruption.

### `--dangerous` — Bypass Tool Approval Gate

Starts the server with the dangerous-tool approval gate disabled. Every tool call executes immediately — no `ask_user` confirmation, no `approve_dangerous_tool()` step required.

**This flag is the only way to enable this mode.** It cannot be toggled via Settings, the API, or any environment variable while the server is running. This prevents a rogue process or prompt injection from silently elevating its own privileges mid-session. The mode is visible in **Settings → Tools & safety → Execution Mode** (read-only status badge) and in a red banner at the top of the **Explorer → Capabilities → Tools** panel.

**The flag survives server restarts** — if `POST /api/admin/restart` is used, the new process inherits `--dangerous` from the original `sys.argv`.

Use only when you fully trust the current session context. Disable by restarting without the flag.

---

## First-Run Checklist

Before your first conversation, verify:

- [ ] `llm_model` is set in Settings
- [ ] `background_model` is set (or left empty to use Primary)
- [ ] `http://localhost:8090/api/health` returns `{"status": "healthy", ...}`
- [ ] If using Ollama: `ollama list` shows the model you configured
- [ ] If using OpenRouter: `OPENROUTER_API_KEY` is in `.env`

---

## Isolated Deployment (Recommended)

> **Why isolate?** Pernix can run shell commands and write files on the host machine. This is intentional — it's what makes it useful as an agent — but it means you should run it in an environment you are comfortable having an AI modify.

### Dedicated VM

The cleanest option for most users. A fresh Linux VM (Ubuntu, Debian, Fedora) lets you:
- Give Pernix a defined set of resources
- Snapshot and restore easily
- Expose only the ports you choose

VirtualBox, Proxmox, and VMware all work well. Allocate at least 2GB RAM and whatever disk space your models and workspace need (Ollama models are typically 4–30GB).

### Container

Pernix ships a `Dockerfile` and `docker-compose.yml` at the repo root. The image builds on Playwright's Python base (`mcr.microsoft.com/playwright/python`), so Chromium for `browse_web` is already included:

```bash
docker compose up -d
```

API keys come from `.env` via `env_file` — secrets stay in the uncommitted `.env`, never in the compose file or the image. The compose file mounts `data/` as a volume so your sessions and memory persist across container restarts. As committed, the `command:` line starts the server with the dangerous-tool approval gate ON. Add `--dangerous` to that line only on a fully trusted box that runs unattended.

### Separate Physical Machine

A small SBC (Raspberry Pi 5 in arm64 mode, mini-PC, or old laptop) dedicated to running Pernix + Ollama works well and keeps your main workstation clean.

---

## Upgrading

```bash
# Pull the latest changes
git pull

# Update dependencies (picks up any new packages)
source .venv/bin/activate
pip install -r requirements.txt

# Restart — database migrations run automatically
python run.py
```

No manual database migration steps are needed. Schema migrations run at startup automatically.

---

## LAN / Mobile Access (Network Mode)

If you want to use Pernix from a phone, tablet, or another machine on your network:

1. **Enable network mode** in Settings: `network_enabled = true`
2. **Restart** the server
3. **Scan the QR code**: run `python run.py --qr` and scan with your phone, or visit the URL printed in the terminal

For the best experience on mobile (no browser certificate warnings, push notifications support), set up trusted TLS certificates with mkcert. See **[deployment/mkcert.md](deployment/mkcert.md)** for instructions.

For the full security model (auth tokens, locked settings, SSRF protections), see **[security.md](security.md)**.
