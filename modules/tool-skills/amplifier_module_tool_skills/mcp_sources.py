"""Optional text-only skill resources over a host-owned MCP connection.

No transport, discovery, credentials, approval workflow or filesystem cache lives
here. Hosts inject ``skills.mcp_source.read_skill(server, uri) -> str`` and must
authorize every read, returning only one exact-URI text resource (never blobs).
This is an adapter over ordinary resources/read, not an MCP skills extension.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any, Protocol
from urllib.parse import urlsplit

import yaml

from .discovery import VALID_NAME_PATTERN, SkillMetadata

MCP_SOURCE_CAPABILITY = "skills.mcp_source"
MAX_SKILL_BYTES = 256 * 1024
_FIELDS = {
    "name", "description", "version", "license", "compatibility", "metadata",
    "user-invocable", "disable-model-invocation",
}


class MCPSkillReader(Protocol):
    async def read_skill(self, server: str, uri: str) -> str:
        """Read through the host's existing authorized connection."""
        ...


def validate_mcp_source(source: Any) -> dict[str, str]:
    """Validate explicit configuration before any host request."""
    if not isinstance(source, dict) or set(source) != {"type", "server", "uri", "sha256"}:
        raise ValueError("MCP skill source requires exactly type, server, uri, sha256")
    if source["type"] != "mcp":
        raise ValueError("Unsupported skill source type")
    for key in ("server", "uri"):
        value = source[key]
        if not isinstance(value, str) or not value or len(value) > 2048 or any(
            c.isspace() or not c.isprintable() for c in value
        ):
            raise ValueError(f"MCP skill source {key} must be a bounded printable identifier")
    uri = urlsplit(source["uri"])
    if not uri.scheme or uri.username is not None or uri.password is not None:
        raise ValueError("MCP skill resource must be an absolute URI without credentials")
    if not isinstance(source["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", source["sha256"]):
        raise ValueError("MCP skill source sha256 must be 64 lowercase hex characters")
    return dict(source)


async def read_mcp_skill(
    source: dict[str, str], reader: MCPSkillReader | None
) -> tuple[SkillMetadata, str]:
    """Read and validate on discovery AND load; failure never uses stale text."""
    source = validate_mcp_source(source)
    if reader is None:
        raise ValueError(f"MCP skill source unavailable: host capability {MCP_SOURCE_CAPABILITY} missing")
    try:
        async with asyncio.timeout(30):
            text = await reader.read_skill(source["server"], source["uri"])
    except Exception as exc:  # Host errors may contain credentials.
        raise ValueError("Host MCP skill read failed or timed out") from exc
    if not isinstance(text, str):
        raise ValueError("MCP skill resource must be text, not binary or structured content")
    if len(text) > MAX_SKILL_BYTES:
        raise ValueError(f"MCP skill resource exceeds {MAX_SKILL_BYTES} bytes")
    raw = text.encode("utf-8")
    if len(raw) > MAX_SKILL_BYTES:
        raise ValueError(f"MCP skill resource exceeds {MAX_SKILL_BYTES} bytes")
    if hashlib.sha256(raw).hexdigest() != source["sha256"]:
        raise ValueError("MCP skill resource integrity mismatch; configured sha256 does not match")
    text = text.removeprefix("\ufeff")
    match = re.fullmatch(r"---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.*)", text, re.DOTALL)
    if not match:
        raise ValueError("MCP skill resource requires YAML frontmatter and a text body")
    try:
        frontmatter = yaml.safe_load(match[1])
    except yaml.YAMLError as exc:
        raise ValueError("MCP skill resource has invalid YAML frontmatter") from exc
    if not isinstance(frontmatter, dict):
        raise ValueError("MCP skill frontmatter must be a mapping")
    unsupported = set(frontmatter) - _FIELDS
    if unsupported:
        raise ValueError(
            "MCP text-only skills do not support these fields (including execution/nested semantics): "
            + ", ".join(sorted(str(key) for key in unsupported))
        )
    name, description = frontmatter.get("name"), frontmatter.get("description")
    if not isinstance(name, str) or len(name) > 64 or not VALID_NAME_PATTERN.fullmatch(name):
        raise ValueError("MCP skill name must be 1-64 lowercase alphanumeric/hyphen characters")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("MCP skill description must be nonempty text up to 1024 characters")
    for key in ("version", "license", "compatibility"):
        if key in frontmatter and (
            not isinstance(frontmatter[key], str) or len(frontmatter[key]) > 500
        ):
            raise ValueError(f"MCP skill {key} must be text up to 500 characters")
    for key in ("user-invocable", "disable-model-invocation"):
        if key in frontmatter and type(frontmatter[key]) is not bool:
            raise ValueError(f"MCP skill {key} must be boolean")
    metadata = frontmatter.get("metadata")
    if metadata is not None and (
        not isinstance(metadata, dict)
        or any(not isinstance(k, str) or not isinstance(v, str) for k, v in metadata.items())
        or "amplifier.completions" in metadata
    ):
        raise ValueError("MCP skill metadata must be string pairs without companion references")
    body = match[2].strip()
    if not body:
        raise ValueError("MCP skill body must be nonempty")
    if "!`" in body or "${SKILL_DIR}" in body:
        raise ValueError("MCP text-only skills do not support shell preprocessing or companion directories")
    return SkillMetadata(
        name=name, description=description, path=None,
        source=f"mcp:{source['server']}:{source['uri']}",
        trusted=False, version=frontmatter.get("version"),
        license=frontmatter.get("license"), compatibility=frontmatter.get("compatibility"),
        metadata=metadata, user_invocable=frontmatter.get("user-invocable", False),
        disable_model_invocation=frontmatter.get("disable-model-invocation", False),
        mcp_source=source,
    ), body