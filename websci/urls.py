"""URL normalization and domain checks."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


class UrlError(ValueError):
    """Raised for URLs that cannot be crawled."""


def normalize_url(url: str, base_url: str | None = None) -> str:
    if not isinstance(url, str) or not url.strip():
        raise UrlError("URL must be a non-empty string.")
    candidate = url.strip()
    try:
        if base_url:
            candidate = urljoin(base_url, candidate)
        split = urlsplit(candidate)
        port = split.port
    except ValueError as exc:
        raise UrlError(f"Malformed URL: {url!r} ({exc})") from exc

    scheme = split.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlError(f"Only http and https URLs can be crawled: {url!r}")
    hostname = (split.hostname or "").lower()
    if not hostname:
        raise UrlError(f"URL is missing a hostname: {url!r}")

    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != (80 if scheme == "http" else 443):
        netloc = f"{netloc}:{port}"
    query = urlencode(sorted(parse_qsl(split.query, keep_blank_values=True)))
    return urlunsplit((scheme, netloc, split.path or "/", query, ""))


def with_scheme(url: str) -> str:
    """Add https:// to a bare host typed on the command line."""
    url = url.strip()
    return url if "://" in url else f"https://{url}"


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def origin_of(url: str) -> str:
    split = urlsplit(url)
    return f"{split.scheme}://{split.netloc}"


def domain_allowed(domain: str, allowed: list[str]) -> bool:
    """Exact host match, treating `www.x` and `x` as the same site."""
    bare = domain.removeprefix("www.")
    return any(bare == item.lower().removeprefix("www.") for item in allowed)
