import argparse
import sys

from . import __version__


def _check(config_path: str) -> int:
    """--check: validate the config without starting the bot. Exit 0 = OK, 2 = problems."""
    from .common.config import check_config

    problems = check_config(config_path)
    if problems:
        print(f"config NOT OK ({config_path}):", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2
    print(f"config OK ({config_path}) · tg-secretary {__version__}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="secretary", description="Private AI Telegram Secretary")
    ap.add_argument("-c", "--config", default="config.toml", help="path to config.toml")
    ap.add_argument("--check", action="store_true",
                    help="only check the config file (exit 0 = OK, 2 = problems), don't start the bot")
    ap.add_argument("--version", action="version", version=f"tg-secretary {__version__}")
    args = ap.parse_args()
    if args.check:
        sys.exit(_check(args.config))
    from .bot_app import main

    sys.exit(main(args.config))
