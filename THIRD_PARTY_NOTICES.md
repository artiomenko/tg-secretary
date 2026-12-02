# Third-party notices

Private AI Telegram Secretary (`tg-secretary`) is released under the [MIT License](LICENSE).
This repository contains **no third-party source code**: the libraries below are installed from PyPI
by `pip` and keep their own licenses. All of them allow use in an MIT-licensed project.

## Python dependencies

| Package | Used for | License | Project |
|---|---|---|---|
| aiogram | Telegram Bot API client | MIT | https://github.com/aiogram/aiogram |
| openai | OpenAI-compatible chat completions client | Apache-2.0 | https://github.com/openai/openai-python |
| PyYAML | front matter in Markdown files | MIT | https://github.com/yaml/pyyaml |
| rapidfuzz | fuzzy contact-name matching | MIT | https://github.com/rapidfuzz/RapidFuzz |
| aiohttp *(installed with aiogram)* | HTTP client/server in the LLM router | Apache-2.0 AND MIT | https://github.com/aio-libs/aiohttp |
| pytest *(dev only)* | tests | MIT | https://github.com/pytest-dev/pytest |
| pytest-asyncio *(dev only)* | async tests | Apache-2.0 | https://github.com/pytest-dev/pytest-asyncio |

These packages pull in their own dependencies (for example aiohttp, pydantic, httpx); see
`pip show <package>` or `pip-licenses` in your environment for the full list.

## External tools and services (not included)

| Name | Role | License / terms |
|---|---|---|
| [hermes-agent](https://github.com/NousResearch/hermes-agent) / [Hermes Desktop](https://hermes-agent.nousresearch.com/desktop) (Nous Research) | recommended KB agent, installed separately | MIT |
| [PolyStrata](https://github.com/simplexai-labs/PolyStrata) | recommended local model server | MIT |
| [Strata](https://github.com/Niko1221/Strata) | local model server | MIT |
| [RustingStrata](https://github.com/RustingStudio/RustingStrata) | local model server | RustingStrata License 1.0 (free use with attribution; no resale) |
| [Ollama](https://ollama.com), [LM Studio](https://lmstudio.ai) | alternative local model servers | their own licenses / terms |
| Gemma 4 and other models | the AI model you download | the model's own license (e.g. Gemma terms of use) |
| [Telegram Bot API](https://core.telegram.org/bots/api) and Telegram Business | messaging platform | [Telegram terms of service](https://telegram.org/tos) |
| Your LLM provider (OpenAI, OpenRouter, a local server, ...) | draft and answer generation | that provider's terms |

## Trademarks

Telegram is a trademark of Telegram FZ-LLC. This project is an independent, unofficial tool and is
**not affiliated with, endorsed by or sponsored by Telegram**. Other product names are the property
of their respective owners.
