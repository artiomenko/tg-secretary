# Choosing the AI model ("the brain")

The secretary writes drafts and answers questions with a **language model (LLM)**. It doesn't come
with one: you point it at an **LLM endpoint**, which is simply a web address where a model answers
requests in the common "OpenAI-compatible" format. That address can be a program on your own PC
(a **local model**) or a paid online service (a **cloud model**).

**We strongly recommend a local model.** This page explains why, which programs to use, and the exact
setup the author runs every day.

## Why a local model

- **Your chats never leave your home.** With a cloud model, every draft sends your persona, the
  contact's card and their recent messages to a company's servers. With a local model it all stays on
  your PC.
- **No provider logs, no training on your data**, and no terms of service that change under you.
- **No per-message cost.** The KB agent re-reads your history regularly; in the cloud that adds up.
- **Keeps working** when a cloud API is down, rate-limited or discontinued.
- Today's open models (Gemma 4, Qwen, ...) write short, natural replies very well. That is all a
  secretary needs.

The trade-off: you need a PC with a reasonable graphics card, and the first answer after a pause is
slower (30–60 seconds while the model "warms up").

## Use a separate, dedicated computer

> **Strong advice:** run the secretary (the bot, its data folder, the local model and Hermes) on a
> **separate computer that has no cloud AI apps installed**: no ChatGPT, Claude, Copilot or Gemini
> desktop apps, no AI coding assistants, no AI browser extensions.
>
> **Why:** the data folder holds *every private conversation* the secretary has seen, as plain
> files. Windows has no simple way to stop a desktop app from reading a folder that your user account
> can read. A cloud AI app with file access (many have it, to "help with your files") could read
> `C:\secretary\data` and send it to its provider, and then all the privacy you gained with a local
> model is gone.
>
> A dedicated PC (an older desktop with a decent GPU is ideal) keeps "nothing leaves the house" true.

Checklist for the secretary PC:

- [ ] Used only for the secretary: a dedicated PC, or at least a dedicated Windows user account.
- [ ] Installed: the local model server (e.g. PolyStrata), Hermes, the secretary. Nothing else AI-related.
- [ ] No cloud AI desktop apps, AI coding tools or AI browser extensions.
- [ ] Disk encryption on (BitLocker: *Settings → Privacy & security → Device encryption*, or
      *BitLocker Drive Encryption* in Control Panel).
- [ ] Backups (they contain your chats) stored somewhere only you can access.
- [ ] If you manage it from another computer, use SSH keys and a VPN such as Tailscale
      ([deployment.md](deployment.md)), not remote-desktop software with cloud AI features.

## Recommended: the Strata family

These programs are the simplest way to run a capable model locally, and they are built to run large
models on **modest, consumer PCs**: they keep part of the model in normal RAM, so a mid-range graphics
card is enough. All of them offer the OpenAI-compatible address the secretary needs.

### PolyStrata (main recommendation)

[github.com/simplexai-labs/PolyStrata](https://github.com/simplexai-labs/PolyStrata) · free, MIT license

A one-click installer for Windows (and Linux) that runs Gemma 4, Qwen and other models. It is built on
Strata (below).

1. Download the ZIP from the project page (green **Code** button → **Download ZIP**) and unzip it,
   for example to `C:\PolyStrata`.
2. Double-click **`START-HERE.bat`**.
3. Answer the setup questions. Choose **Gemma 4** as the model; for everything else, pressing Enter
   accepts the recommended choice.
4. Wait: it downloads the model (Gemma 4 26B-A4B is about 11–17 GB) and starts it. While the model
   loads, the PC can be slow or unresponsive for 1–3 minutes. Don't close the window.
5. Open <http://127.0.0.1:8080> in a browser: you should see PolyStrata's monitor page.

The secretary's address is then **`http://127.0.0.1:8080/v1`**. No API key is needed for local use.
Next time, start it again with `START-HERE.bat` (no re-download); closing its window stops the model.

Hardware for Gemma 4 26B-A4B, per PolyStrata's docs: NVIDIA RTX 20-series or newer with **8 GB+
VRAM** (AMD in beta), about **18 GB RAM** besides the graphics card, a recent NVIDIA driver. Check the
project page for the current requirements.

### Strata

[github.com/Niko1221/Strata](https://github.com/Niko1221/Strata) · free, MIT license

The original engine PolyStrata is built on, focused on Qwen models. Install it with the Windows
installer from its **Releases** page, then run `strata launch`. Use the address it prints, with `/v1`
at the end, as the secretary's `base_url`.

### RustingStrata

[github.com/RustingStudio/RustingStrata](https://github.com/RustingStudio/RustingStrata) · its own
license (free to use with credit; RustingStrata itself may not be sold)

A fast engine for GGUF models (including Gemma 4) that runs models bigger than your graphics memory.
It has a PowerShell installer (see its README) and serves `http://127.0.0.1:8080/v1`.

## Also works

If your PC meets their requirements, these are fine too:

| Program | Address for the secretary | Notes |
|---|---|---|
| [Ollama](https://ollama.com) | `http://127.0.0.1:11434/v1` | use the model name shown by `ollama list` |
| [LM Studio](https://lmstudio.ai) | `http://127.0.0.1:1234/v1` | turn on the local server in the Developer tab |

If drafts fail with errors about JSON or "tools", set `json_mode = false` and/or `tools = false` in
`[llm]`.

Cloud services (OpenAI, OpenRouter, ...) work as well: use their address and an API key. Read
[Why a local model](#why-a-local-model) first.

## The author's setup: Windows + PolyStrata + Gemma 4

The secretary is developed and used daily on this setup:

- one Windows PC that stays on, used only for the secretary
- PolyStrata serving **Gemma 4 26B-A4B** (quantization *QAT UD-Q4_K_XL*)
- the secretary and Hermes on the same PC, both talking to PolyStrata

The `[llm]` part of `config.toml`:

```toml
[llm]
base_url = "http://127.0.0.1:8080/v1"
api_key = "local"                          # any text; PolyStrata doesn't check it locally
model = "gemma-4-26b-a4b-qat-ud-q4_k_xl"   # the id from http://127.0.0.1:8080/v1/models
temperature = 1                            # Gemma's recommended setting
timeout = 180                              # the first answer after a pause can take 30-60 s
max_retries = 2
json_mode = true
tools = true
extra_body = { chat_template_kwargs = { enable_thinking = false } }   # no "thinking": much faster drafts
```

Why these values:

- **`model`**: open <http://127.0.0.1:8080/v1/models> in a browser and copy the `id` shown there; it
  depends on the size you picked in PolyStrata.
- **`enable_thinking = false`**: Gemma 4 can "think" before answering. For short chat replies that
  only adds delay.
- **`timeout = 180`**: generous, because a model that was idle needs time to load the prompt.
- **Hermes** needs a context of at least **64K tokens**; choose that (or more) in PolyStrata's setup
  questions if you run Hermes against it.

### Optional: a faster model on a second PC

If you have another, stronger PC at home, the [LLM router](deployment.md#llm-router) can send requests
there first and fall back to PolyStrata on the secretary PC when that PC is off. Use only **local**
models on both, so your chats still stay at home, and allow the second PC's model port only from the
secretary PC.
