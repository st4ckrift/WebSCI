"""Logging setup. Messages go to stderr so stdout stays usable in pipes."""

import logging


def configure_logging(verbosity: int = 0) -> None:
    level = logging.WARNING if verbosity == 0 else logging.INFO if verbosity == 1 else logging.DEBUG
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(level)
    for noisy in ("httpx", "httpcore", "sentence_transformers", "chromadb", "urllib3", "filelock", "trafilatura"):
        logging.getLogger(noisy).setLevel(logging.ERROR if verbosity < 2 else logging.INFO)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
