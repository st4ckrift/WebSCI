import logging
from datetime import datetime, UTC

class StructuredFormatter(logging.Formatter):
    def format(self, record):
        timestamp = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%d %H:%M:%S")
        level = record.levelname[:4].upper().ljust(5)
        
        comp = record.name.split('.')[-1]
        
        # Determine component mapping for cleaner output if desired, or just use the module name
        if comp == "api":
            comp = "api"
        elif comp == "crawler":
            comp = "crawler"
        elif comp == "storage":
            comp = "storage"
        elif comp == "indexer":
            comp = "indexer"
        elif comp == "frontier":
            comp = "frontier"
        elif comp == "scraper":
            comp = "scraper"
        elif comp == "search":
            comp = "search"
        elif comp == "crawl_manager":
            comp = "manager"
        elif comp == "maintenance":
            comp = "maintenance"
        else:
            comp = comp

        comp = comp.ljust(8)
        
        # Prevent some duplicate / repetitive info if needed by logic
        msg = record.getMessage()
        
        return f"[{timestamp}] {level} {comp} {msg}"

class DeduplicateFilter(logging.Filter):
    def __init__(self):
        super().__init__()
        self.last_log = None

    def filter(self, record):
        msg = record.getMessage()
        if self.last_log == msg:
            return False
        self.last_log = msg
        return True

def configure_logging(level: int = logging.INFO) -> None:
    # Clear existing handlers
    root = logging.getLogger()
    for h in root.handlers[:]:
        root.removeHandler(h)
        
    handler = logging.StreamHandler()
    handler.setFormatter(StructuredFormatter())
    handler.addFilter(DeduplicateFilter())
    root.addHandler(handler)
    root.setLevel(level)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)

def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
