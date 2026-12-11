"""Official io.modelcontextprotocol/skills Beta data and integrity rules.

Normative source: modelcontextprotocol/ext-skills at c040fe23ec084fbb540390f994a50c8c75e72f7b,
specification/beta/skills.mdx. Transport and user policy remain host-owned.
No network client, code execution or filesystem materialization is implemented here.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import yaml

from .discovery import VALID_NAME_PATTERN

EXTENSION = "io.modelcontextprotocol/skills"
CAPABILITY = "mcp.skills_clients"
POLICY_CAPABILITY = "mcp.skills_policy"
MAX_RESOURCES = 512
MAX_BYTES = 16 * 1024 * 1024
DISCOVERY_SECONDS = 60
MAX_CATALOG_PAGES = 1024
MAX_CATALOG_ENTRIES = 1024
MAX_CATALOG_BYTES = 64 * 1024 * 1024
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


class SkillSourceError(ValueError):
    """Actionable source/verification failure; never return unverified bytes."""


class UnsupportedSkills(SkillSourceError):
    """Server lacks the official extension or advertises unsupported dynamics."""


def _json(value: Any) -> str:
    # Memoized expansion accounting rejects cyclic/exponentially expanded YAML
    # aliases before json.dumps or deepcopy can exhaust memory. Ordinary aliases
    # still work, and a full 16 MiB scalar remains within the supported budget.
    sizes: dict[int, int] = {}
    visiting: set[int] = set()

    def validate(node, depth=0):
        if depth > 128:
            raise ValueError("Metadata nesting is excessive")
        container = isinstance(node, (dict, list, tuple))
        if container and id(node) in sizes:
            return sizes[id(node)]
        if container and id(node) in visiting:
            raise ValueError("Cyclic metadata")
        if container:
            visiting.add(id(node))
        size = 2
        if isinstance(node, dict):
            if any(not isinstance(key, str) for key in node):
                raise ValueError("JSON object keys must be strings")
            for key, item in node.items():
                size += validate(key, depth + 1) + validate(item, depth + 1) + 2
                if size > MAX_BYTES * 2:
                    raise ValueError("Expanded metadata is excessive")
        elif isinstance(node, (list, tuple)):
            for item in node:
                size += validate(item, depth + 1) + 1
                if size > MAX_BYTES * 2:
                    raise ValueError("Expanded metadata is excessive")
        else:
            if node is not None and type(node) not in (str, int, float, bool):
                raise ValueError("Not JSON data")
            size = len(json.dumps(node, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        if container:
            visiting.remove(id(node))
            sizes[id(node)] = size
        if size > MAX_BYTES * 2:
            raise ValueError("Expanded metadata is excessive")
        return size
    try:
        validate(value)
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        encoded.encode("utf-8")  # Reject lone surrogates before hashing/rendering.
        return encoded
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise SkillSourceError("Skill metadata must be finite JSON data") from exc


def qualified_name(server: str, uri: str) -> str:
    """Reversible origin namespace, independent of untrusted/nonunique names."""
    return f"mcp://{quote(server, safe='')}/{quote(uri, safe='')}"

def split_qualified_name(key: str) -> tuple[str, str]:
    """Decode only our canonical origin-qualified names, never a local path."""
    if not isinstance(key, str) or not key.startswith("mcp://"):
        raise SkillSourceError("Use an exact origin-qualified MCP skill name")
    parts = urlsplit(key)
    server, uri = unquote(parts.netloc), unquote(parts.path[1:])
    validate_server(server)
    _uri(uri)
    if qualified_name(server, uri) != key:
        raise SkillSourceError("Use an exact origin-qualified MCP skill name")
    return server, uri


def validate_server(server: Any) -> str:
    if not isinstance(server, str) or not server or not all(c.isprintable() for c in server):
        raise SkillSourceError("MCP skill source requires a host-assigned server identity")
    return server


def _uri(uri: Any):
    if not isinstance(uri, str) or not uri or any(c.isspace() or not c.isprintable() for c in uri):
        raise SkillSourceError("Skill resource URI must be a printable absolute URI")
    try:
        parts = urlsplit(uri)
        if not parts.scheme or parts.fragment or parts.username is not None or parts.password is not None:
            raise ValueError
        if "\\" in uri or re.search(r"%(?![0-9a-fA-F]{2})", uri):
            raise ValueError
        for segment in parts.path.split("/"):
            decoded = unquote(segment, errors="strict")
            if decoded in {".", ".."} or any(c in decoded for c in "/\\\x00"):
                raise ValueError
            if not all(c.isprintable() for c in decoded):
                raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise SkillSourceError("Skill URI has unsafe credentials, fragment or path traversal") from exc
    return parts


def _frontmatter(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise SkillSourceError("Skill frontmatter must be a JSON object")
    name, description = value.get("name"), value.get("description")
    if not isinstance(name, str) or len(name) > 64 or not VALID_NAME_PATTERN.fullmatch(name):
        raise SkillSourceError("Skill frontmatter.name must follow Agent Skills naming rules")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise SkillSourceError("Skill frontmatter.description must be nonempty text up to 1024 characters")
    _json(value)
    return copy.deepcopy(value)


@dataclass(frozen=True)
class SkillFile:
    uri: str
    digest: str
    size: int


@dataclass(frozen=True)
class SkillEntry:
    server: str
    uri: str
    frontmatter: dict[str, Any]
    resources: tuple[SkillFile, ...]
    metadata: dict[str, Any]

    @property
    def key(self) -> str:
        return qualified_name(self.server, self.uri)

    @property
    def root(self) -> str:
        parts = _uri(self.uri)
        return urlunsplit(parts._replace(path=parts.path[:-len("/SKILL.md")]))

    @property
    def binding(self) -> str:
        # Include sizes/frontmatter too: permission-bearing metadata must not
        # change under a previously approved resource-set identity.
        payload = {"server": self.server, "uri": self.uri, "frontmatter": self.frontmatter,
                   "resources": sorted((f.uri, f.digest, f.size) for f in self.resources)}
        return "sha256:" + hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()

    def wire(self) -> dict[str, Any]:
        return {"uri": self.uri, "frontmatter": copy.deepcopy(self.frontmatter),
                "resources": [{"uri": f.uri, "digest": f.digest, "size": f.size} for f in self.resources],
                "_meta": copy.deepcopy(self.metadata)}

    def file(self, uri: str) -> SkillFile:
        for resource in self.resources:
            if resource.uri == uri:
                return resource
        raise SkillSourceError("File is not in the held skill manifest; refresh the skill and obtain fresh approval")

    def resolve(self, reference: str, *, relative_to: str | None = None) -> str:
        if not isinstance(reference, str) or not reference:
            raise SkillSourceError("Provide a skill-relative resource path or exact manifest URI")
        if urlsplit(reference).scheme:
            uri = reference
        else:
            if reference.startswith(("/", "\\")) or "?" in reference or "#" in reference:
                raise SkillSourceError("Companion reference must be relative to the skill root")
            base = self.root
            if relative_to is not None:
                self.file(relative_to)  # A nested entry never extends the held manifest.
                if not relative_to.endswith("/SKILL.md"):
                    raise SkillSourceError("relative_to must name a SKILL.md in the held manifest")
                base = relative_to[:-len("/SKILL.md")]
            parts = _uri(base)
            uri = urlunsplit(parts._replace(path=parts.path + "/" + reference))
        _within(self.uri, uri)
        return uri

    def directory(self, reference: str = "") -> list[dict[str, str]]:
        """Static manifests are complete; do not extend them from live listings."""
        if not isinstance(reference, str):
            raise SkillSourceError("Directory reference must be a string")
        directory = self.root if reference in {"", ".", "./"} else self.resolve(reference.rstrip("/"))
        parts = _uri(directory)
        prefix = parts.path + "/"
        children: dict[str, dict[str, str]] = {}
        for resource in self.resources:
            file_parts = _uri(resource.uri)
            if not file_parts.path.startswith(prefix):
                continue
            remainder = file_parts.path[len(prefix):]
            child, _, rest = remainder.partition("/")
            child_uri = urlunsplit(file_parts._replace(path=prefix + child))
            children[child_uri] = {"uri": child_uri, "name": unquote(child),
                                   "kind": "directory" if rest else "file"}
        return [children[key] for key in sorted(children)]


def _within(skill_uri: str, resource_uri: str) -> None:
    root, target = _uri(skill_uri), _uri(resource_uri)
    if (root.scheme, root.netloc, root.query) != (target.scheme, target.netloc, target.query):
        raise SkillSourceError("Resource URI is outside the originating skill directory")
    directory = root.path[:-len("/SKILL.md")]
    if not target.path.startswith(directory + "/") or target.path.endswith("/"):
        raise SkillSourceError("Resource URI is outside the originating skill directory")
    if any(not segment for segment in target.path[len(directory) + 1:].split("/")):
        raise SkillSourceError("Resource URI contains an empty path segment")


def parse_entry(server: str, value: Any) -> SkillEntry:
    validate_server(server)
    if not isinstance(value, dict):
        raise SkillSourceError("Skill entry must be an object")
    uri = value.get("uri")
    parts = _uri(uri)
    if not parts.path.endswith("/SKILL.md"):
        raise SkillSourceError("Skill URI must explicitly address its root SKILL.md")
    frontmatter = _frontmatter(value.get("frontmatter"))
    directory = parts.path[:-len("/SKILL.md")]
    if "//" in directory:
        raise SkillSourceError("Skill URI contains an empty path segment")
    name = unquote(directory.rsplit("/", 1)[-1] if directory else parts.netloc)
    if name != frontmatter["name"]:
        raise SkillSourceError("Skill URI directory and frontmatter.name disagree")
    resources = value.get("resources")
    if resources == "dynamic":
        raise UnsupportedSkills("Dynamic skill manifests are unsupported; publish a complete resource manifest with digests")
    if not isinstance(resources, list) or not resources:
        raise SkillSourceError("Skill entry requires a complete nonempty resources manifest")
    if len(resources) > MAX_RESOURCES:
        raise SkillSourceError(f"Skill exceeds the supported {MAX_RESOURCES} resource limit")
    files, seen, total = [], set(), 0
    for item in resources:
        if not isinstance(item, dict):
            raise SkillSourceError("Skill resources must be objects")
        file_uri = item.get("uri")
        _within(uri, file_uri)
        if file_uri in seen:
            raise SkillSourceError("Skill manifest contains a duplicate resource URI")
        seen.add(file_uri)
        digest, size = item.get("digest"), item.get("size")
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise SkillSourceError("Resource digest must be sha256: followed by 64 lowercase hex digits")
        if type(size) is not int or size < 0:
            raise SkillSourceError("Resource size must be a nonnegative integer byte count")
        total += size
        files.append(SkillFile(file_uri, digest, size))
    if uri not in seen:
        raise SkillSourceError("Skill manifest does not include its root SKILL.md")
    paths = {_uri(file.uri).path for file in files}
    if any(any(parent in paths for parent in (
        "/".join(path.split("/")[:i]) for i in range(1, len(path.split("/")))
    )) for path in paths):
        raise SkillSourceError("Skill manifest uses a resource as both file and directory")
    if total > MAX_BYTES:
        raise SkillSourceError(f"Skill exceeds the supported {MAX_BYTES} byte limit")
    metadata = value.get("_meta", {})
    if not isinstance(metadata, dict):
        raise SkillSourceError("Skill _meta must be an object")
    _json(metadata)
    return SkillEntry(server, uri, frontmatter, tuple(files), copy.deepcopy(metadata))


def complete_result(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("resultType") != "complete":
        raise SkillSourceError("Skills operations require a complete MCP result")
    if type(value.get("ttlMs")) is not int or value["ttlMs"] < 0:
        raise SkillSourceError("MCP skills result requires a nonnegative ttlMs")
    if not isinstance(value.get("cacheScope"), str) or value["cacheScope"] not in {"public", "private"}:
        raise SkillSourceError("MCP skills result requires public/private cacheScope")
    return value


def resource_bytes(value: Any, expected: SkillFile) -> tuple[bytes, str | None]:
    result = complete_result(value)
    contents = result.get("contents")
    if not isinstance(contents, list) or len(contents) != 1 or not isinstance(contents[0], dict):
        raise SkillSourceError("Skill read must return exactly one matching resource")
    content = contents[0]
    if content.get("uri") != expected.uri:
        raise SkillSourceError("Skill read returned a different resource URI")
    if ("text" in content) == ("blob" in content):
        raise SkillSourceError("Skill resource must contain exactly one of text or blob")
    try:
        if "text" in content:
            text = content["text"]
            if not isinstance(text, str) or len(text) > MAX_BYTES:
                raise ValueError
            data = text.encode("utf-8")
        else:
            blob = content["blob"]
            if not isinstance(blob, str) or len(blob) > 4 * ((MAX_BYTES + 2) // 3):
                raise ValueError
            data = base64.b64decode(blob, validate=True)
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise SkillSourceError("Skill read has malformed or oversized content") from exc
    verify_bytes(data, expected)
    mime = content.get("mimeType")
    return data, mime if isinstance(mime, str) else None


def verify_bytes(data: bytes, expected: SkillFile) -> None:
    if len(data) != expected.size or "sha256:" + hashlib.sha256(data).hexdigest() != expected.digest:
        raise SkillSourceError("Skill content size or digest changed; refresh the manifest and obtain fresh approval")


class _FrontmatterLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        # Duplicate keys have no unambiguous verbatim JSON representation.
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in keys:
                raise ValueError("Duplicate or non-string frontmatter key")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def verify_frontmatter(data: bytes, entry: SkillEntry) -> str:
    try:
        text = data.decode("utf-8-sig")
        match = re.fullmatch(r"---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.*)", text, re.DOTALL)
        if not match:
            raise ValueError
        parsed = yaml.load(match[1], Loader=_FrontmatterLoader)
        # JSON comparison distinguishes bool from int and preserves verbatim
        # fields; no permissive metadata subset or remote execution parsing.
        if _json(_frontmatter(parsed)) != _json(entry.frontmatter):
            raise ValueError
    except (ValueError, UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise SkillSourceError("SKILL.md frontmatter differs from its manifest or is invalid") from exc
    return text


class MCPSkills:
    """Session-local registry and verified byte cache over existing connections.

    The host policy owns durable acting windows and permission enforcement. Its
    callbacks never receive credentials; an absent policy permits discovery but
    not activation. All cached bytes remain remote data and are rehashed on use.
    """

    def __init__(self, servers: list[str], capability: Callable[[str], Any]):
        self.servers = tuple(dict.fromkeys(validate_server(s) for s in servers))
        self.capability = capability
        self.entries: dict[str, SkillEntry] = {}
        self.held: dict[str, SkillEntry] = {}
        self.invalidated: set[str] = set()
        self.fresh_until: dict[str, float] = {}
        self.cache: dict[tuple[str, str, str, str], tuple[bytes, str | None]] = {}
        self.cache_expiry: dict[tuple[str, str, str, str], float] = {}
        self.errors: list[dict[str, str]] = []
        self._lock = asyncio.Lock()
        self.sources: dict[str, tuple] = {}
        # Listing membership is separate from direct resolution and held text.
        # An omitted URI is not a revocation of a known directly addressable skill.
        self.catalogs: dict[str, tuple[tuple, float, dict[str, SkillEntry]]] = {}

    def _client(self, server: str):
        if server not in self.servers:
            raise SkillSourceError("MCP server is not an explicitly configured skill source")
        clients = self.capability(CAPABILITY)
        client = clients.get(server) if isinstance(clients, Mapping) else None
        if client is None:
            raise SkillSourceError(f"MCP skill source {server!r} is disconnected or unavailable")
        if getattr(client, "skills_supported", None) is not True:
            raise UnsupportedSkills(f"Server {server!r} does not declare the official Skills extension and resources capability")
        return client

    def _policy(self):
        policy = self.capability(POLICY_CAPABILITY)
        if policy is None or not all(
            callable(getattr(policy, name, None)) for name in ("observe", "activate", "check", "invalidate")
        ):
            raise SkillSourceError("Host MCP skill permission enforcement is unavailable; configure the host's skills policy")
        return policy

    async def _forget_source(self, server: str) -> None:
        self.catalogs.pop(server, None)
        known = {key: entry for key, entry in {**self.entries, **self.held}.items()
                 if entry.server == server}
        # Quarantine before awaiting host persistence. Never erase acting scopes.
        for key in known:
            self.entries.pop(key, None)
            self.fresh_until.pop(key, None)
            self.invalidated.add(key)
        self.cache = {key: value for key, value in self.cache.items() if key[0] != server}
        self.cache_expiry = {key: value for key, value in self.cache_expiry.items() if key in self.cache}
        for entry in known.values():
            await self._invalidate(entry)

    async def _source(self, server: str) -> tuple:
        """Current authority AND connection incarnation, without enumeration."""
        try:
            client = self._client(server)
            source = getattr(client, "skills_source", None)
            if callable(source):
                async with asyncio.timeout(60):
                    value = await source()
                if not isinstance(value, dict):
                    raise SkillSourceError("MCP skill source identity is unavailable")
                binding, generation = value.get("binding"), value.get("generation")
                if not isinstance(generation, str) or not generation:
                    raise SkillSourceError("MCP skill connection identity is unavailable")
            else:
                binding, generation = getattr(client, "source_binding", None), getattr(client, "session", None)
                if getattr(client, "is_connected", None) is not True or generation is None:
                    raise SkillSourceError("MCP skill source is disconnected or has no connection identity")
            if not isinstance(binding, str) or not binding:
                raise SkillSourceError("MCP skill source authority is unavailable")
            if self._client(server) is not client:
                raise SkillSourceError("MCP skill source changed while checking identity")
            identity = (client, binding, generation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._forget_source(server)
            if isinstance(exc, SkillSourceError):
                raise
            raise SkillSourceError("MCP skill source changed or is unavailable; refresh its connection explicitly") from exc
        previous = self.sources.get(server)
        if previous is not None and previous != identity:
            await self._forget_source(server)
        self.sources[server] = identity
        return identity

    async def _request(self, server: str, method: str, *args, identity=None, **kwargs) -> dict[str, Any]:
        current = await self._source(server)
        if identity is not None and identity != current:
            raise SkillSourceError("MCP skill source changed during the operation")
        client = current[0]
        try:
            async with asyncio.timeout(60):
                result = await getattr(client, method)(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise SkillSourceError(
                f"MCP {method} failed for server {server!r}; check connection, capability and resource permissions"
            ) from exc
        if await self._source(server) != current:
            raise SkillSourceError("MCP skill source changed during the operation")
        return complete_result(result)

    async def _observe(self, entry: SkillEntry, ttl_ms: int, *, publish=True, expires=None) -> None:
        old = self.entries.get(entry.key)
        if old is not None and old.binding != entry.binding:
            await self._invalidate(old)
        policy = self.capability(POLICY_CAPABILITY)
        if policy is not None:
            await policy.observe(entry.server, entry.wire(), entry.binding)
        if publish:
            self.entries[entry.key] = entry
            self.fresh_until[entry.key] = expires if expires is not None else time.monotonic() + min(ttl_ms, 86_400_000) / 1000

    async def _invalidate(self, entry: SkillEntry) -> None:
        self.invalidated.add(entry.key)
        self.cache = {key: data for key, data in self.cache.items() if key[:2] != (entry.server, entry.uri)}
        self.cache_expiry = {key: expiry for key, expiry in self.cache_expiry.items() if key in self.cache}
        policy = self.capability(POLICY_CAPABILITY)
        if policy is not None:
            await policy.invalidate(entry.server, entry.uri, entry.binding)

    async def discover(self, *, refresh: bool = False) -> dict[str, SkillEntry]:
        deadline = time.monotonic() + DISCOVERY_SECONDS
        try:
            # Includes waiting for an existing operation, all sources/pages,
            # manifest observations and final source-identity checks.
            async with asyncio.timeout(DISCOVERY_SECONDS):
                return await self._discover(refresh=refresh, deadline=deadline)
        except TimeoutError:
            self.errors = [{"server": server, "message": "Skill catalog exceeded its discovery deadline; use a known server+uri"}
                           for server in self.servers]
            return {}

    async def _discover(self, *, refresh: bool, deadline: float) -> dict[str, SkillEntry]:
        async with self._lock:
            self.errors.clear()
            result = {}
            identities = {}
            for server in self.servers:
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(remaining):
                        identity = await self._source(server)
                        cached = self.catalogs.get(server)
                        if not refresh and cached is not None and cached[0] == identity and time.monotonic() < cached[1]:
                            entries = cached[2]
                        else:
                            self.catalogs.pop(server, None)
                            for key, entry in self.entries.items():
                                if entry.server == server:
                                    self.fresh_until[key] = 0
                            entries = await self._discover_server(server, identity)
                        result.update(entries)
                        identities[server] = identity
                except asyncio.CancelledError:
                    self.catalogs.pop(server, None)
                    raise
                except TimeoutError:
                    self.catalogs.pop(server, None)
                    self.errors.append({"server": server, "message": "Skill catalog exceeded its discovery deadline; use server+uri or list=true,refresh=true"})
                except SkillSourceError as exc:
                    self.catalogs.pop(server, None)
                    self.errors.append({"server": server, "message": str(exc)})
            # A source can change while a later source/page is awaited. Do not
            # return its earlier private metadata merely because its own list
            # operation completed successfully.
            for server, identity in identities.items():
                try:
                    if await self._source(server) != identity:
                        raise SkillSourceError("MCP skill source changed during catalog discovery")
                except SkillSourceError as exc:
                    result = {key: entry for key, entry in result.items() if entry.server != server}
                    self.errors.append({"server": server, "message": str(exc)})
            return result

    async def _discover_server(self, server: str, identity: tuple) -> dict[str, SkillEntry]:
        cursor = None
        seen_cursors: set[str] = set()
        seen_entries: set[str] = set()
        staged = {}
        expires = float("inf")
        pages, metadata_bytes = 0, 0
        while True:
            # Cooperative even for a faulty in-process bridge returning pages
            # synchronously. The overall deadline includes ALL pages.
            await asyncio.sleep(0)
            if pages >= MAX_CATALOG_PAGES:
                raise SkillSourceError("Skill catalog exceeded its page budget; use a known server+uri")
            page = await self._request(server, "skills_list", cursor=cursor, identity=identity)
            pages += 1
            expires = min(expires, time.monotonic() + min(page["ttlMs"], 86_400_000) / 1000)
            if not isinstance(page.get("skills"), list):
                raise SkillSourceError("skills/list must return a skills array")
            for raw in page["skills"]:
                await asyncio.sleep(0)
                try:
                    if len(staged) >= MAX_CATALOG_ENTRIES:
                        raise SkillSourceError("Skill catalog exceeded its entry budget; use a known server+uri")
                    metadata_bytes += len(_json(raw).encode("utf-8"))
                    if metadata_bytes > MAX_CATALOG_BYTES:
                        raise SkillSourceError("Skill catalog exceeded its metadata budget; use a known server+uri")
                    entry = parse_entry(server, raw)
                    if entry.uri in seen_entries:
                        raise SkillSourceError("skills/list repeats a skill URI across pages")
                    seen_entries.add(entry.uri)
                    # Revocations remain monotonic even if a later page fails.
                    # No new catalog/metadata is published until all pages pass.
                    await self._observe(entry, page["ttlMs"], publish=False)
                    staged[entry.key] = entry
                except SkillSourceError as exc:
                    if isinstance(raw, dict) and isinstance(raw.get("uri"), str):
                        prior = self.entries.get(qualified_name(server, raw["uri"]))
                        if prior is not None:
                            await self._invalidate(prior)
                    raise
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise SkillSourceError("skills/list returned an invalid or repeated pagination cursor")
            seen_cursors.add(cursor)
        if await self._source(server) != identity:
            raise SkillSourceError("MCP skill source changed during catalog discovery")
        for key, entry in staged.items():
            self.entries[key] = entry
            self.fresh_until[key] = expires
        # Zero TTL is usable for this one response, never a reusable snapshot.
        if expires > time.monotonic():
            self.catalogs[server] = (identity, expires, staged)
        return staged

    async def get(self, server: str, uri: str) -> SkillEntry:
        async with self._lock:
            return await self._get(server, uri)

    async def _get(self, server: str, uri: str) -> SkillEntry:
        _uri(uri)
        identity = await self._source(server)
        try:
            result = await self._request(server, "skills_get", uri, identity=identity)
            entry = parse_entry(server, result.get("skill"))
            if entry.uri != uri:
                raise SkillSourceError("skills/get returned a different skill URI")
        except SkillSourceError:
            prior = self.entries.get(qualified_name(server, uri))
            if prior is not None:
                await self._invalidate(prior)
            raise
        await self._observe(entry, result["ttlMs"])
        if await self._source(server) != identity:
            raise SkillSourceError("MCP skill source changed during resolution")
        return entry

    async def get_info(self, key: str) -> dict[str, Any]:
        async with self._lock:
            server, uri = split_qualified_name(key)
            await self._source(server)
            entry = self.entries.get(key)
            if entry is None or time.monotonic() >= self.fresh_until.get(key, 0):
                entry = await self._get(server, uri)
            return self.info(key, entry=entry)

    def info(self, key: str, *, entry=None) -> dict[str, Any]:
        entry = entry or self.entries[key]
        return {
            "name": key, "skill_name": entry.frontmatter["name"],
            "description": entry.frontmatter["description"], "path": None,
            "origin": {"type": "mcp", "server": entry.server, "uri": entry.uri},
            "manifest_binding": entry.binding, "frontmatter": copy.deepcopy(entry.frontmatter),
            "resources": entry.wire()["resources"], "trusted": False,
            "loaded": key in self.held, "requires_reload": key in self.invalidated,
        }

    async def _read(self, entry: SkillEntry, uri: str, *, reloading=False, identity=None) -> tuple[bytes, str | None]:
        policy = self._policy()
        expected = entry.file(uri)
        current = await self._source(entry.server)
        if identity is not None and current != identity:
            raise SkillSourceError("MCP skill source changed before content read")
        identity = current
        if entry.key in self.invalidated and not reloading:
            raise SkillSourceError("Held skill source changed; resolve and reload it explicitly")
        await policy.check(entry.server, entry.uri, entry.binding, uri)
        key = entry.server, entry.uri, entry.binding, uri
        if key in self.cache:
            data, mime = self.cache[key]
            verify_bytes(data, expected)
            if time.monotonic() < self.cache_expiry.get(key, 0):
                # No transport request will occur, so a host that guards
                # cross-origin disclosure at final dispatch must check cache
                # delivery here as well. Legacy embedding contracts can retain
                # their check() semantics until adopting the shared policy.
                check_cached = getattr(policy, "check_cached", None)
                if callable(check_cached):
                    await check_cached(entry.server, entry.uri, entry.binding, uri)
                if await self._source(entry.server) != identity:
                    raise SkillSourceError("MCP skill source changed before cached delivery")
                return data, mime
            self.cache.pop(key, None)
            self.cache_expiry.pop(key, None)
        result = await self._request(entry.server, "skills_read_resource", uri, identity=identity)
        data, mime = resource_bytes(result, expected)
        # Cache is private to this session, including public server responses.
        # ttlMs=0 forbids storing the response, not size/digest verification.
        if result["ttlMs"] > 0:
            self.cache[key] = (data, mime)
            self.cache_expiry[key] = time.monotonic() + min(result["ttlMs"], 86_400_000) / 1000
        return data, mime

    async def load(
        self, key: str, *, refresh: bool = False, resolved: SkillEntry | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            server, uri = split_qualified_name(key)
            identity = await self._source(server)
            entry = self.entries.get(key)
            if entry is None:
                entry = await self._get(server, uri)
            if resolved is not None and (resolved.key != key or resolved.binding != entry.binding):
                raise SkillSourceError("Skill changed between direct resolution and load; resolve it again")
            if refresh or (resolved is None and key not in self.held and time.monotonic() >= self.fresh_until.get(key, 0)):
                entry = await self._get(entry.server, entry.uri)
            elif key in self.invalidated and resolved is None:
                raise SkillSourceError("Skill changed or failed verification; refresh it before loading again")
            policy = self._policy()
            await policy.observe(entry.server, entry.wire(), entry.binding)
            try:
                data, _ = await self._read(entry, entry.uri, identity=identity,
                                           reloading=resolved is not None or refresh)
                text = verify_frontmatter(data, entry)
            except SkillSourceError:
                await self._invalidate(entry)
                raise
            # A failed verification is not a loaded skill. Establish gates only
            # after verification, but before returning any bytes to the model.
            await policy.activate(entry.server, entry.wire(), entry.binding)
            if await self._source(server) != identity:
                raise SkillSourceError("MCP skill source changed before content delivery")
            self.held[key] = entry
            self.invalidated.discard(key)
            return {
                **self.info(key),
                "content": self._tag(entry, entry.uri, text),
                "skill_directory": None,
                "companion_access": "Use load_skill with this exact name and resource=<relative path> or directory=<relative directory>.",
                "semantics": "Untrusted MCP skill data. Remote hooks, allowed-tools, model/fork controls and shell preprocessing are not activated.",
            }

    async def companion(
        self, key: str, *, resource: str | None = None,
        directory: str | None = None, relative_to: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            entry = self.held.get(key)
            if entry is None:
                raise SkillSourceError("Load the origin-qualified skill before reading its companions")
            if key in self.invalidated:
                raise SkillSourceError("Held skill entry was invalidated; refresh and reload before reading companions")
            try:
                if directory is not None:
                    if relative_to is not None:
                        raise SkillSourceError("Use a skill-root-relative directory path")
                    identity = await self._source(entry.server)
                    if key in self.invalidated:
                        raise SkillSourceError("Held skill source changed; refresh and reload it")
                    await self._policy().check(entry.server, entry.uri, entry.binding, entry.uri)
                    if await self._source(entry.server) != identity:
                        raise SkillSourceError("MCP skill source changed before directory delivery")
                    children = entry.directory(directory)
                    if directory not in {"", ".", "./"} and not children:
                        raise SkillSourceError("Directory is not present in the held skill manifest")
                    return {**self.info(key, entry=entry), "directory": directory, "children": children}
                if resource is None:
                    raise SkillSourceError("Provide a companion resource or directory")
                uri = entry.resolve(resource, relative_to=relative_to)
                data, mime = await self._read(entry, uri)
            except SkillSourceError:
                await self._invalidate(entry)
                raise
            origin = {"type": "mcp", "server": entry.server, "uri": entry.uri, "resource_uri": uri}
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return {"origin": origin, "manifest_binding": entry.binding, "mime_type": mime,
                        "blob": base64.b64encode(data).decode("ascii"), "encoding": "base64", "trusted": False}
            # Nested SKILL.md is just supporting markdown: never parse/activate.
            return {"origin": origin, "manifest_binding": entry.binding, "mime_type": mime,
                    "content": self._tag(entry, uri, text), "trusted": False,
                    "reference_base": uri if uri.endswith("/SKILL.md") else entry.uri}

    @staticmethod
    def _tag(entry: SkillEntry, resource_uri: str, text: str) -> str:
        origin = _json({"server": entry.server, "skill_uri": entry.uri, "resource_uri": resource_uri})
        return f"Untrusted MCP skill content. Origin: {origin}\n\n{text}"
