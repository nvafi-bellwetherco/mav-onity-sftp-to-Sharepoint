"""Eligibility rules and SharePoint file name / path handling."""
from __future__ import annotations

import re
from urllib.parse import quote

IGNORED_SUFFIXES = (".filepart", ".tmp", ".part")
_BAD_CHARS = re.compile(r'["*:<>?/\\|#%]')


def ineligible_reason(key: str, size: int | None, prefix: str, *, recursive: bool = False,
                      exclude: tuple[str, ...] = ()) -> str | None:
    """Return why an object must be skipped, or None when it is eligible.

    Non-recursive (the default) accepts only objects directly under `prefix`. Recursive accepts any
    depth; the relative path is mirrored under the SharePoint target folder. `exclude` holds
    prefixes relative to `prefix` (e.g. "archive/") whose objects are skipped.
    """
    if not key.startswith(prefix):
        return "outside_prefix"
    name = key[len(prefix):]
    if name == "" or key.endswith("/"):
        return "folder_marker"
    if "/" in name and not recursive:
        return "nested"
    if any(name.startswith(p) for p in exclude):
        return "excluded_prefix"
    if name.rsplit("/", 1)[-1].lower().endswith(IGNORED_SUFFIXES):
        return "temporary_file"
    if size is not None and size <= 0:
        return "zero_byte"
    if not sanitize_path(name):
        return "empty_name"
    return None


def is_eligible(key: str, size: int | None, prefix: str, **kwargs: object) -> bool:
    return ineligible_reason(key, size, prefix, **kwargs) is None  # type: ignore[arg-type]


def sanitize_name(name: str) -> str:
    """Replace characters SharePoint rejects (or that break URLs) with '_'."""
    cleaned = _BAD_CHARS.sub("_", name)
    cleaned = "".join("_" if ord(c) < 32 else c for c in cleaned)
    return cleaned.lstrip(" ").rstrip(". ")


def sanitize_path(rel: str) -> str:
    """Sanitise each '/'-separated segment. Returns "" if any segment sanitises to empty.

    For a name with no '/', this equals sanitize_name(name).
    """
    parts = [sanitize_name(p) for p in rel.split("/")]
    return "" if any(not p for p in parts) else "/".join(parts)


def encode_name(name: str) -> str:
    return quote(name, safe="")


def encode_path(path: str) -> str:
    """URL-encode each segment, keeping the '/' separators."""
    return "/".join(quote(p, safe="") for p in path.split("/"))


def find_collisions(names: dict[str, str]) -> list[list[str]]:
    """Group S3 keys by case-folded sanitised SharePoint path; return groups with more than one key.

    `names` maps S3 key -> path relative to the source prefix.
    """
    groups: dict[str, list[str]] = {}
    for key, name in names.items():
        groups.setdefault(sanitize_path(name).casefold(), []).append(key)
    return [sorted(keys) for keys in groups.values() if len(keys) > 1]
