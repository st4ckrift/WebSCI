# Decisions

## URL canonicalization policy

The project now uses one canonical URL representation everywhere identifiers are derived from URLs.

Policy:
- lowercase scheme
- lowercase host
- remove fragments
- sort query parameters alphabetically
- preserve path case
- preserve trailing slash for non-root paths

Reason:
Preserving trailing slashes avoids collapsing URLs such as `/docs/` and `/docs` into the same identifier before we have site-specific evidence that they are equivalent. This makes the canonical URL safer to reuse later for frontier keys, raw file naming, database identifiers, vector IDs, and search results.
