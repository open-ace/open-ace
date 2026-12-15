"""Issue #3582: per-issuer content-filter mode for external delegation tokens.

A single normalization entry point shared by the file policy backend, the
DB policy backend, and the admin API so all three validate identically:
strict string values only, no coercion, no case-folding.
"""

FILTER_MODES = frozenset({"off", "enforce"})
DEFAULT_FILTER_MODE = "off"


def normalize_filter_mode(value: object) -> str | None:
    """Return the canonical filter_mode string, or None if invalid.

    Strict by design (mirrors the other issuer policy fields): only the
    exact strings "off" / "enforce" are accepted. Non-strings, booleans,
    case variants, and whitespace are all invalid — callers decide the
    failure semantics (file policy fails the load, DB skips the issuer,
    admin returns 400).
    """
    if isinstance(value, str) and value in FILTER_MODES:
        return value
    return None
