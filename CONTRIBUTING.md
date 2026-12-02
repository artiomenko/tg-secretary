# Contributing

Thanks for helping improve Private AI Telegram Secretary! Bug reports, docs fixes and pull requests are
welcome.

## Before you open an issue

- Search existing issues first.
- **Redact your data.** Never paste your `config.toml`, bot token, API keys, Telegram user ids of
  other people, or real chat text. Replace them with placeholders (`123456:TOKEN`, `Anna`, ...).
- Include: OS, Python version, the commit you run (`git log -1 --oneline`), what you expected, what
  happened, and the relevant lines of `logs/secretary.log` (redacted).

## Development setup

```powershell
git clone https://github.com/artiomenko/tg-secretary.git
cd tg-secretary
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

The tests need no Telegram account or LLM: they use fake Telegram updates and a stub
OpenAI-compatible server. Use a **separate test bot** (its own token) when you try changes by hand;
only one process may poll a token at a time.

## Making changes

- Keep changes focused; one topic per pull request.
- Add or update tests under `tests/` for behaviour changes, and make sure `python -m pytest` passes.
- The bot and the KB agent share files only through the formats in
  [agent/CONTRACT.md](agent/CONTRACT.md). If you change a file format, update the contract,
  `scripts/validate_kb.py` and the examples in `agent/examples/` in the same pull request.
- Update the docs in `docs/` (and `config.example.toml` for new settings) when you change behaviour.
- Add a line under "Unreleased" in [CHANGELOG.md](CHANGELOG.md).
- Example and test data must be invented. Never commit real conversations.

## Code style

Python 3.11+, type hints, standard library first, small modules. Follow the style of the surrounding
code; comments explain *why*, not *what*.

Maintainers: how to publish a version is in [docs/releasing.md](docs/releasing.md).

By contributing you agree that your contributions are licensed under the [MIT License](LICENSE).
