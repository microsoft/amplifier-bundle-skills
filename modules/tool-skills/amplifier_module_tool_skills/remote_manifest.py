"""Validate Skills-over-MCP manifests and bytes. No transport or filesystem access."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

import yaml


class RemoteError(ValueError):
    """Safe to return to the caller (never includes unverified resource contents)."""


MAX_FILES = 512
MAX_BYTES = 16 * 1024 * 1024
MAX_URI = 4096
MAX_PATH_SEGMENTS = 64
MAX_FRONTMATTER = 64 * 1024
MAX_NODES = 4096
MAX_DEPTH = 32


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise RemoteError(message)


def complete(result: Any) -> dict:
    _check(
        isinstance(result, dict)
        and result.get("resultType") == "complete"
        and type(result.get("ttlMs")) is int
        and result["ttlMs"] >= 0
        and result.get("cacheScope") in ("public", "private"),
        "Expected a complete, cache-scoped MCP result.",
    )
    return result


def _segment(segment: str) -> str:
    """Accept a single unambiguous URI spelling. Never resolve it on the host."""
    try:
        decoded = unquote(segment, errors="strict")
        canonical = quote(decoded, safe="-._~!$&'()*+,;=")
    except UnicodeError:
        raise RemoteError("Invalid UTF-8 in resource path.") from None
    _check(
        bool(decoded)
        and decoded not in (".", "..")
        and not any(c in "/\\:%?#@" or unicodedata.category(c)[0] == "C" for c in decoded)
        and segment == canonical,
        "Unsafe or noncanonical resource path segment.",
    )
    return decoded


def skill_root(uri: Any) -> tuple[str, str]:
    _check(isinstance(uri, str) and 0 < len(uri) <= MAX_URI, "Invalid skill URI.")
    # Preserve the exact wire spelling. Native schemes may use an empty
    # authority (file:///...) or a path without an authority (scheme:/...).
    # These are MCP resource identifiers; never resolve them on this host.
    parts = re.fullmatch(r"([A-Za-z][A-Za-z0-9+.-]*):(/*)([^/?#][^?#]*)/SKILL\.md", uri)
    _check(parts is not None, "Expected a hierarchical skill URI ending in /SKILL.md.")
    assert parts is not None
    scheme, slashes, path = parts.groups()
    _check(
        len(slashes) <= 3 and (scheme.lower() != "skill" or slashes == "//"), "Invalid skill URI."
    )
    _check(path.count("/") < MAX_PATH_SEGMENTS, "Skill root exceeds path depth limit.")
    segments = [_segment(part) for part in path.split("/")]
    return uri.removesuffix("/SKILL.md"), segments[-1]


def relative_path(path: Any) -> str:
    _check(isinstance(path, str) and 0 < len(path) <= MAX_URI, "Expected a relative resource path.")
    _check(path.count("/") < MAX_PATH_SEGMENTS, "Resource exceeds path depth limit.")
    for segment in path.split("/"):
        _segment(segment)
    return path


def _canonical_fields(obj: Any) -> str:
    """Type-sensitive, bounded JSON comparison (Python considers True == 1)."""
    nodes = chars = 0

    def visit(value: Any, depth: int) -> None:
        nonlocal nodes, chars
        nodes += 1
        _check(nodes <= MAX_NODES and depth <= MAX_DEPTH, "Frontmatter is too complex.")
        if isinstance(value, str):
            chars += len(value)
            _check(chars <= MAX_FRONTMATTER, "Frontmatter is too large.")
        elif type(value) is dict:
            for key, child in value.items():
                _check(isinstance(key, str), "Frontmatter keys must be strings.")
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif type(value) is list:
            for child in value:
                visit(child, depth + 1)
        elif type(value) is int:
            _check(value.bit_length() <= 1024, "Frontmatter integer is too large.")
        else:
            _check(
                value is None
                or type(value) is bool
                or (type(value) is float and math.isfinite(value)),
                "Frontmatter must be JSON data.",
            )

    visit(obj, 0)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class File:
    uri: str
    size: int
    digest: str


@dataclass(frozen=True)
class Entry:
    uri: str
    name: str
    description: str
    fields_json: str
    files: tuple[File, ...]

    def metadata(self, server: str) -> dict:
        return {
            "remote_server": server,
            "remote_uri": self.uri,
            "frontmatter": json.loads(self.fields_json),
            "resources": [{"uri": f.uri, "size": f.size, "digest": f.digest} for f in self.files],
        }


# Local skill execution knobs are not meaningful (or safe) on this data-only path.
_LOCAL_FIELDS = {
    "context",
    "agent",
    "hooks",
    "auto-load",
    "allowed-tools",
    "model",
    "model-role",
    "provider-preferences",
    "scripts",
    "script",
    "command",
    "user-invocable",
    "disable-model-invocation",
    "shortcut",
}


def parse_entry(value: Any, expected_uri: str | None = None) -> Entry:
    _check(isinstance(value, dict), "Invalid remote skill entry.")
    uri = value.get("uri")
    root, directory_name = skill_root(uri)
    _check(expected_uri is None or uri == expected_uri, "skills/get returned another skill URI.")
    fm = value.get("frontmatter")
    _check(isinstance(fm, dict), "Missing remote skill frontmatter.")
    fields = _canonical_fields(fm)
    name, description = fm.get("name"), fm.get("description")
    _check(
        isinstance(name, str)
        and name == directory_name
        and len(name) <= 64
        and name == name.lower()
        and all(part.isalnum() for part in name.split("-"))
        and isinstance(description, str)
        and 0 < len(description) <= 1024
        and bool(description.strip()),
        "Invalid skill name, directory name, or description.",
    )
    metadata = fm.get("metadata", {})
    _check(
        isinstance(metadata, dict) and all(isinstance(v, str) for v in metadata.values()),
        "Agent Skills metadata must map strings to strings.",
    )
    if "compatibility" in fm:
        compatibility = fm["compatibility"]
        _check(
            isinstance(compatibility, str) and 1 <= len(compatibility) <= 500,
            "Invalid Agent Skills compatibility text.",
        )
    _check(
        # The Agent Skills allowed-tools string is metadata, never a grant. Keep
        # it for exact comparison; this path returns only the verified Markdown
        # body and never passes the field to local invocation machinery.
        not any(
            k.replace("_", "-").lower() in _LOCAL_FIELDS
            for k in fm
            if not (k == "allowed-tools" and isinstance(fm[k], str))
        ),
        "Remote skill requests unsupported execution, permissions, or local invocation settings.",
    )
    resources = value.get("resources")
    _check(resources != "dynamic", "Dynamic remote skills have no verifiable manifest.")
    _check(
        isinstance(resources, list) and 0 < len(resources) <= MAX_FILES,
        "Expected a manifest with 1–512 files.",
    )
    by_path: dict[str, File] = {}
    total = 0
    for item in resources:
        _check(isinstance(item, dict), "Invalid manifest resource.")
        file_uri, size, digest = item.get("uri"), item.get("size"), item.get("digest")
        _check(
            isinstance(file_uri, str)
            and len(file_uri) <= MAX_URI
            and file_uri.startswith(root + "/"),
            "Resource URI outside skill root.",
        )
        path = relative_path(file_uri[len(root) + 1 :])
        _check(path not in by_path, "Duplicate resource URI.")
        _check(type(size) is int and size >= 0, "Invalid resource size.")
        total += size
        _check(total <= MAX_BYTES, "Remote skill exceeds 16 MiB.")
        _check(
            isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is not None,
            "Expected a lowercase sha256: digest.",
        )
        by_path[path] = File(file_uri, size, digest)
    _check("SKILL.md" in by_path, "Manifest does not include its SKILL.md.")
    # Sorting with a slash puts a file immediately before its first descendant,
    # even when siblings contain characters sorting before '/'.
    paths = sorted(by_path, key=lambda path: path + "/")
    for path, following in zip(paths, paths[1:]):
        _check(not following.startswith(path + "/"), "Conflicting file and directory paths.")
    return Entry(uri, name, description, fields, tuple(by_path[p] for p in paths))


class _FrontmatterLoader(yaml.SafeLoader):
    """Reject ambiguous keys, aliases, and overly complex YAML before construction."""

    depth = nodes = 0

    def compose_node(self, parent, index):
        self.depth += 1
        self.nodes += 1
        _check(
            self.depth <= MAX_DEPTH and self.nodes <= MAX_NODES, "YAML frontmatter is too complex."
        )
        _check(not self.check_event(yaml.AliasEvent), "YAML aliases are not supported.")
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        keys: set[str] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            _check(isinstance(key, str) and key not in keys, "Invalid or duplicate YAML key.")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


_DELIMITER = re.compile(r"^---[ \t]*\r?(?:\n|\Z)", re.MULTILINE)


def verified_body(raw: bytes, entry: Entry) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise RemoteError("SKILL.md is not UTF-8.") from None
    first = _DELIMITER.match(text, 0, MAX_FRONTMATTER + 1)
    last = _DELIMITER.search(text, first.end(), MAX_FRONTMATTER + 1) if first else None
    # The bounded regex endpos must not be mistaken for the actual end of file.
    if not first or not last or (last.end() != len(text) and text[last.end() - 1] != "\n"):
        raise RemoteError("Missing or oversized SKILL.md YAML frontmatter.")
    try:
        fields = yaml.load(text[first.end() : last.start()], Loader=_FrontmatterLoader)
        matches = _canonical_fields(fields) == entry.fields_json
    except (yaml.YAMLError, ValueError, OverflowError):
        raise RemoteError("Invalid SKILL.md YAML frontmatter.") from None
    _check(matches, "SKILL.md frontmatter differs from the approved entry.")
    return text[last.end() :]


def verified_bytes(result: Any, file: File) -> bytes:
    contents = complete(result).get("contents")
    _check(
        isinstance(contents, list) and len(contents) == 1 and isinstance(contents[0], dict),
        "Expected exactly one resource in resources/read.",
    )
    item = contents[0]
    _check(item.get("uri") == file.uri, "resources/read returned another URI.")
    _check(("text" in item) != ("blob" in item), "Expected exactly one of text or blob.")
    if "text" in item:
        text = item["text"]
        _check(isinstance(text, str) and len(text) <= file.size, "Resource size mismatch.")
        try:
            raw = text.encode("utf-8")
        except UnicodeError:
            raise RemoteError("Invalid UTF-8 resource.") from None
    else:
        blob = item["blob"]
        _check(
            isinstance(blob, str) and len(blob) == 4 * ((file.size + 2) // 3),
            "Encoded resource size mismatch.",
        )
        try:
            raw = base64.b64decode(blob, validate=True)
        except ValueError:
            raise RemoteError("Invalid base64 resource.") from None
    _check(len(raw) == file.size, "Resource size mismatch.")
    _check("sha256:" + hashlib.sha256(raw).hexdigest() == file.digest, "Resource digest mismatch.")
    return raw
