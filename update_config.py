import re

with open("src/config.py", "r") as f:
    config_py = f.read()

# Add a method to AppConfig to perform validation
validation_method = """
    def __post_init__(self):
        from urllib.parse import urlparse
        if self.max_pages <= 0:
            raise ConfigError("max_pages must be > 0.")
        if self.max_depth < 0:
            raise ConfigError("max_depth must be >= 0.")
        if self.concurrency.global_limit <= 0:
            raise ConfigError("concurrency.global_limit must be > 0.")
        if self.concurrency.per_domain <= 0:
            raise ConfigError("concurrency.per_domain must be > 0.")
        if self.politeness.min_delay_seconds < 0:
            raise ConfigError("politeness.min_delay_seconds must be >= 0.")
        if self.fetch.jitter_seconds < 0:
            raise ConfigError("fetch.jitter_seconds must be >= 0.")
        if self.fetch.robots_timeout_seconds < 0:
            raise ConfigError("fetch.robots_timeout_seconds must be >= 0.")
        if self.playwright.navigation_timeout_ms < 0:
            raise ConfigError("playwright.navigation_timeout_ms must be >= 0.")
        if self.playwright.stabilization_delay_ms < 0:
            raise ConfigError("playwright.stabilization_delay_ms must be >= 0.")
        if self.indexing.embedding_batch_size <= 0:
            raise ConfigError("indexing.embedding_batch_size must be > 0.")
            
        allowed_set = set()
        for domain in self.allowed_domains:
            if domain in allowed_set:
                raise ConfigError(f"Duplicate allowed domain: {domain}")
            allowed_set.add(domain)
            
        for seed in self.seeds:
            parsed = urlparse(seed)
            if not parsed.scheme or not parsed.netloc:
                raise ConfigError(f"Malformed URL in seeds: {seed}")
                
        if not self.embedding_model.strip():
            raise ConfigError("embedding_model must be a valid non-empty string.")
        # If it's a completely bogus string like "%%$$!!", models will crash, but let's at least enforce format:
        import string
        allowed_chars = set(string.ascii_letters + string.digits + "-_./")
        if not set(self.embedding_model).issubset(allowed_chars):
            raise ConfigError("embedding_model name contains invalid characters.")

"""

# We have `class AppConfig:` let's replace it with `class AppConfig:` + the method
# We need to drop frozen=True if we want __post_init__ or it works with frozen=True too
# Wait, dataclasses with frozen=True support __post_init__.
config_py = config_py.replace('class AppConfig:\n', 'class AppConfig:\n' + validation_method)

with open("src/config.py", "w") as f:
    f.write(config_py)

print("config.py updated")
