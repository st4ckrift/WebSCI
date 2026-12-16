"""Run WebSCI from a checkout: `python main.py <command>`."""

from pathlib import Path

from websci.cli import main

if __name__ == "__main__":
    raise SystemExit(main(default_project=Path(__file__).resolve().parent))
