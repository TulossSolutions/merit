"""Pure SEO and canonical URL helpers (zero database queries)."""
from urllib.parse import urlencode


def _with_script_prefix(request, path: str) -> str:
    prefix = (request.META.get("SCRIPT_NAME") or "").rstrip("/")
    if prefix and path.startswith("/") and path != prefix and not path.startswith(prefix + "/"):
        return f"{prefix}{path}"
    return path


def build_canonical_url(request, path=None, params=None) -> str:
    """Build an absolute canonical URL preserving script prefix and proxy scheme.

    Drops arbitrary query parameters (utm_*, fbclid, page=1, unknown keys) and
    keeps only the explicitly provided (key, value) pairs with truthy values.
    """
    target = _with_script_prefix(request, path) if path is not None else request.path
    base = request.build_absolute_uri(target)
    if not params:
        return base
    filtered = [(key, str(value)) for key, value in params if value not in (None, "")]
    if not filtered:
        return base
    return f"{base}?{urlencode(filtered)}"
