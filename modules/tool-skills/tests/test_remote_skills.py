"""Public remote-skills consumer contract; no MCP SDK, processes, or servers.

The provider fakes return plain MCP 2026-07-28 result dictionaries. All behavior
under test is reached through SkillsTool.execute, not consumer private helpers.
"""

import asyncio
import base64
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_module_tool_skills import SkillsTool, on_session_ready
from amplifier_module_tool_skills.remote_skills import ReadOnlyRemoteSkillGate

pytestmark = pytest.mark.asyncio

SERVER = "docs"
ROOT = "skill://docs/review"
URI = ROOT + "/SKILL.md"
TEXT_URI = ROOT + "/references/checklist.md"
BLOB_URI = ROOT + "/assets/icon.bin"
BODY = "Review the résumé using references/checklist.md.\n"
FIXTURES = Path(__file__).parent / "fixtures" / "skills"


def complete(**payload):
    return {
        "resultType": "complete",
        "ttlMs": 0,
        "cacheScope": "private",
        **payload,
    }


def document(frontmatter, body=BODY):
    # JSON is valid YAML and preserves the complete advertised JSON frontmatter.
    return f"---\n{json.dumps(frontmatter, ensure_ascii=False)}\n---\n{body}".encode()


def resource(uri, data):
    return {
        "uri": uri,
        "size": len(data),
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
    }


class MemoryServer:
    def __init__(self, uri=URI, frontmatter=None, body=BODY):
        self.uri = uri
        frontmatter = frontmatter or {
            "name": "review",
            "description": "Review a sample document.",
        }
        root = uri.rsplit("/", 1)[0]
        self.files = {
            uri: document(frontmatter, body),
            root + "/references/checklist.md": "Check the résumé date.\n".encode(),
            root + "/assets/icon.bin": b"\x00\xff\x80PNG\r\n",
        }
        self.entry = {
            "uri": uri,
            "frontmatter": copy.deepcopy(frontmatter),
            "resources": [resource(key, data) for key, data in self.files.items()],
        }
        self.entries = {uri: self.entry}
        self.pages = None
        self.get_reply = None
        self.read_reply = None

    def set_document(self, frontmatter, body=BODY):
        self.entry["frontmatter"] = copy.deepcopy(frontmatter)
        self.files[self.uri] = document(frontmatter, body)
        self.entry["resources"][0] = resource(self.uri, self.files[self.uri])


class MemoryProvider:
    """bind returns the same local lease until the connection changes."""

    def __init__(self, **servers):
        self.states = servers or {SERVER: MemoryServer()}
        self.trace = []
        self.generations = dict.fromkeys(self.states, 0)
        self.bindings = {server: BoundConnection(self, server, 0) for server in self.states}

    def servers(self):
        return list(self.states)

    def bind(self, server):
        self.trace.append(("bind", server))
        if server not in self.states:
            raise ValueError("unlisted server")
        return self.bindings[server]

    def reconnect(self, server=SERVER):
        self.generations[server] += 1
        self.bindings[server] = BoundConnection(self, server, self.generations[server])


class BoundConnection:
    def __init__(self, provider, server, generation):
        self.provider, self.server, self.generation = provider, server, generation

    def check(self):
        if self.provider.generations[self.server] != self.generation:
            raise RuntimeError("bound connection invalidated by reconnect")

    async def list_page(self, cursor=None):
        self.check()
        self.provider.trace.append(("list", self.server, cursor))
        state = self.provider.states[self.server]
        if callable(state.pages):
            reply = state.pages(cursor)
        elif state.pages is not None:
            reply = state.pages[cursor]
        else:
            reply = complete(skills=list(state.entries.values()))
        if isinstance(reply, Exception):
            raise reply
        self.check()
        return copy.deepcopy(reply)

    async def get(self, uri):
        self.check()
        self.provider.trace.append(("get", self.server, uri))
        state = self.provider.states[self.server]
        reply = state.get_reply
        if callable(reply):
            reply = reply(uri)
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            if uri not in state.entries:
                raise ValueError("unknown skill URI")
            reply = complete(skill=state.entries[uri])
        self.check()
        return copy.deepcopy(reply)

    async def read(self, uri):
        self.check()
        self.provider.trace.append(("read", self.server, uri))
        state = self.provider.states[self.server]
        reply = state.read_reply
        if callable(reply):
            reply = reply(uri)
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            data = state.files[uri]
            if uri.endswith(".bin"):
                content = {"blob": base64.b64encode(data).decode()}
            else:
                content = {"text": data.decode()}
            reply = complete(contents=[{"uri": uri, **content}])
        self.check()
        return copy.deepcopy(reply)


class HostApproval:
    def __init__(self, provider, decision="allow", on_request=None):
        self.provider, self.decision, self.on_request = provider, decision, on_request
        self.calls = []

    async def request_approval(self, prompt, options, timeout, default):
        self.calls.append(
            {"prompt": prompt, "options": options, "timeout": timeout, "default": default}
        )
        self.provider.trace.append(("approval",))
        if self.on_request:
            self.on_request()
        if isinstance(self.decision, Exception):
            raise self.decision
        return self.decision


def consumer(
    provider=None,
    *,
    decision="allow",
    host=True,
    callback=None,
    local=False,
    scope=True,
    config=None,
):
    provider = provider or MemoryProvider()
    approval = HostApproval(provider, decision)
    capabilities = {"mcp.skills": provider}
    if scope is not None:
        capabilities["skills.remote_scope"] = (
            scope if callable(scope) else AsyncMock(return_value=scope)
        )
    if callback is not None:
        capabilities["skills.remote_approval"] = callback
    coordinator = SimpleNamespace(
        config={},
        get_capability=capabilities.get,
        hooks=SimpleNamespace(emit=AsyncMock()),
        approval_system=approval if host else None,
    )
    tool = SkillsTool(config or {}, coordinator, resolved_dirs=[FIXTURES] if local else [])
    return tool, provider, approval, coordinator


def remote(action="load", uri=URI, server=SERVER, **extra):
    return {
        "remote_server": server,
        "remote_uri": uri,
        "remote_action": action,
        **extra,
    }


def calls(provider, method):
    return [event for event in provider.trace if event[0] == method]


def failed(result):
    assert result.success is False, result


def catalog_failed(result, server=SERVER):
    """Catalog may preserve local results with an explicit per-server error."""
    if result.success:
        assert not result.output.get("remote_skills"), result.output
        diagnostic = json.dumps(result.output).lower()
        assert "error" in diagnostic and server in diagnostic, result.output
    else:
        failed(result)


def no_reads(provider, approval=None):
    assert calls(provider, "read") == []
    if approval is not None:
        assert approval.calls == []


async def test_direct_uri_not_in_catalog_loads_without_prior_listing():
    state = MemoryServer()
    state.pages = {None: complete(skills=[])}
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))

    result = await tool.execute(remote())

    assert result.success, result
    assert BODY.strip() in result.output["content"]
    assert result.output["remote_server"] == SERVER
    assert result.output["remote_uri"] == URI
    assert "skill_directory" not in result.output
    assert len(approval.calls) == 1
    assert calls(provider, "read") == [("read", SERVER, URI)]
    assert provider.trace.index(("approval",)) < provider.trace.index(("read", SERVER, URI))
    request = approval.calls[0]
    assert request["default"] == "deny"
    assert "allow" in request["options"] and "deny" in request["options"]
    assert request["timeout"] > 0
    assert SERVER in request["prompt"] and URI in request["prompt"]


@pytest.mark.parametrize("action", ["info", "load", "read"])
async def test_unlisted_server_is_rejected_before_binding_or_reading(action):
    tool, provider, approval, _ = consumer()
    extra = {"remote_path": "references/checklist.md"} if action == "read" else {}
    result = await tool.execute(remote(action, server="not-allowed", **extra))
    failed(result)
    assert not calls(provider, "bind")
    no_reads(provider, approval)


async def test_catalog_and_search_preserve_local_remote_and_cross_server_collisions():
    first_uri = "skill://docs/python-standards/SKILL.md"
    first = MemoryServer(first_uri, {"name": "python-standards", "description": "Remote résumé"})
    second_uri = "skill://other/python-standards/SKILL.md"
    second = MemoryServer(
        second_uri,
        {"name": "python-standards", "description": "Other résumé"},
    )
    tool, provider, approval, _ = consumer(MemoryProvider(docs=first, other=second), local=True)

    listing = await tool.execute({"list": True})
    assert listing.success, listing
    assert any(row["name"] == "python-standards" for row in listing.output["skills"])
    assert {
        (row["remote_server"], row["remote_uri"], row["name"], row["description"])
        for row in listing.output["remote_skills"]
    } == {
        (SERVER, first_uri, "python-standards", "Remote résumé"),
        ("other", second_uri, "python-standards", "Other résumé"),
    }
    search = await tool.execute({"search": "RÉSUMÉ"})
    assert search.success, search
    assert len(search.output["remote_skills"]) == 2
    missing = await tool.execute({"search": "not-in-either-catalog"})
    assert missing.success and missing.output["remote_skills"] == []
    no_reads(provider, approval)

    provider.trace.clear()
    info = await tool.execute({"info": "python-standards"})
    loaded = await tool.execute({"skill_name": "python-standards"})
    assert info.success and loaded.success
    assert "remote_server" not in info.output
    assert "remote_uri" not in loaded.output
    assert provider.trace == [], "Name-only operations must stay local"


async def test_remote_only_name_is_not_a_local_load_or_info_alias():
    tool, provider, approval, _ = consumer()
    assert (await tool.execute({"list": True})).success
    provider.trace.clear()
    failed(await tool.execute({"skill_name": "review"}))
    failed(await tool.execute({"info": "review"}))
    assert provider.trace == []
    no_reads(provider, approval)


async def test_info_is_metadata_only_even_for_an_unlisted_direct_uri():
    state = MemoryServer()
    state.pages = {None: complete(skills=[])}
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    result = await tool.execute(remote("info"))
    assert result.success, result
    assert "content" not in result.output and "blob" not in result.output
    no_reads(provider, approval)


async def test_empty_pages_and_empty_string_cursor_are_followed_opaquely():
    state = MemoryServer()
    state.pages = {
        None: complete(skills=[], nextCursor=""),
        "": complete(skills=[], nextCursor="opaque +/= token"),
        "opaque +/= token": complete(skills=[state.entry]),
    }
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    result = await tool.execute({"list": True})
    assert result.success, result
    assert len(result.output["remote_skills"]) == 1
    assert calls(provider, "list") == [
        ("list", SERVER, None),
        ("list", SERVER, ""),
        ("list", SERVER, "opaque +/= token"),
    ]
    no_reads(provider, approval)


@pytest.mark.parametrize("mode", ["cycle", "unbounded", "exception", "malformed"])
async def test_catalog_failures_are_finite_and_do_not_erase_local_skills(mode):
    state = MemoryServer()
    seen = []

    def pages(cursor):
        seen.append(cursor)
        if len(seen) >= 4096:
            raise AssertionError("consumer did not bound pagination")
        if mode == "cycle":
            return complete(skills=[], nextCursor="repeat")
        if mode == "unbounded":
            return complete(skills=[], nextCursor=f"page-{len(seen)}")
        if mode == "exception":
            raise RuntimeError("synthetic list failure")
        return complete(skills="not a skill array")

    state.pages = pages
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state), local=True)
    result = await asyncio.wait_for(tool.execute({"list": True}), timeout=3)
    catalog_failed(result)
    assert 0 < len(seen) < 4096
    if mode == "cycle":
        assert len(seen) <= 3
    if result.success:
        assert any(row["name"] == "python-standards" for row in result.output["skills"])
    assert (await tool.execute({"info": "python-standards"})).success
    no_reads(provider, approval)


@pytest.mark.parametrize("action", ["info", "load"])
@pytest.mark.parametrize("problem", ["unknown", "mismatched"])
async def test_unknown_or_mismatched_get_uri_fails_before_content(action, problem):
    state = MemoryServer()
    if problem == "unknown":
        state.get_reply = ValueError("unknown skill URI")
    else:
        state.get_reply = complete(skill={**state.entry, "uri": ROOT + "/other/SKILL.md"})
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote(action)))
    assert calls(provider, "get") == [("get", SERVER, URI)]
    no_reads(provider, approval)


@pytest.mark.parametrize("decision", ["deny", None, True, "ALLOW", TimeoutError("timeout")])
async def test_host_approval_denial_or_non_allow_response_cannot_reach_content(decision):
    tool, provider, approval, _ = consumer(decision=decision)
    failed(await tool.execute(remote()))
    assert approval.calls
    assert all(request["default"] == "deny" for request in approval.calls)
    no_reads(provider)


@pytest.mark.parametrize(
    "claim", [{"approved": True}, {"approval": "allow"}, {"remote_approved": True}]
)
async def test_model_arguments_cannot_claim_approval(claim):
    tool, provider, _, _ = consumer(host=False)
    failed(await tool.execute(remote(**claim)))
    no_reads(provider)
    assert not {"approved", "approval", "remote_approved"} & set(tool.input_schema["properties"])


async def test_absent_approval_channel_fails_closed():
    tool, provider, _, _ = consumer(host=False)
    failed(await tool.execute(remote()))
    no_reads(provider)


@pytest.mark.parametrize("decision", [False, None, 1, "allow", {"approved": True}])
async def test_approval_capability_requires_literal_true(decision):
    callback = AsyncMock(return_value=decision)
    tool, provider, _, _ = consumer(host=False, callback=callback)
    failed(await tool.execute(remote()))
    callback.assert_awaited_once()
    no_reads(provider)


async def test_approval_capability_is_async_request_dict_not_model_authority():
    callback = AsyncMock(return_value=True)
    tool, provider, _, _ = consumer(host=False, callback=callback)
    result = await tool.execute(remote())
    assert result.success, result
    callback.assert_awaited_once()
    args, kwargs = callback.await_args
    assert len(args) == 1 and isinstance(args[0], dict) and not kwargs
    request = json.dumps(args[0])
    assert SERVER in request and URI in request
    assert calls(provider, "read") == [("read", SERVER, URI)]


async def test_companions_return_text_or_base64_without_a_local_directory():
    tool, provider, approval, _ = consumer()
    failed(await tool.execute(remote("read", remote_path="references/checklist.md")))
    no_reads(provider, approval)
    assert (await tool.execute(remote())).success
    provider.trace.clear()
    text = await tool.execute(remote("read", remote_path="references/checklist.md"))
    binary = await tool.execute(remote("read", remote_path="assets/icon.bin"))
    assert text.success and binary.success
    assert text.output["content"] == "Check the résumé date.\n"
    assert base64.b64decode(binary.output["blob"], validate=True) == b"\x00\xff\x80PNG\r\n"
    for result in (text, binary):
        assert result.output["remote_server"] == SERVER
        assert result.output["remote_uri"] == URI
        assert "skill_directory" not in result.output
    assert len(approval.calls) == 1
    assert calls(provider, "read") == [
        ("read", SERVER, TEXT_URI),
        ("read", SERVER, BLOB_URI),
    ]


async def test_nested_skill_is_companion_data_and_loading_it_needs_fresh_consent():
    state = MemoryServer()
    nested_uri = ROOT + "/nested/SKILL.md"
    nested_fm = {"name": "nested", "description": "Nested data"}
    state.files[nested_uri] = document(nested_fm, "Nested body.\n")
    nested_resource = resource(nested_uri, state.files[nested_uri])
    state.entry["resources"].append(nested_resource)
    state.entries[nested_uri] = {
        "uri": nested_uri,
        "frontmatter": nested_fm,
        "resources": [nested_resource],
    }
    tool, provider, approval, coordinator = consumer(MemoryProvider(docs=state))

    assert (await tool.execute(remote())).success
    assert calls(provider, "read") == [("read", SERVER, URI)]
    nested = await tool.execute(remote("read", remote_path="nested/SKILL.md"))
    assert nested.success and nested.output["content"] == state.files[nested_uri].decode()
    assert not coordinator.hooks.emit.await_args_list
    approval.decision = "deny"
    before = list(calls(provider, "read"))
    approvals_before = len(approval.calls)
    failed(await tool.execute(remote(uri=nested_uri)))
    assert len(approval.calls) == approvals_before + 1
    assert calls(provider, "read") == before


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        "..",
        "../secrets",
        "/etc/passwd",
        "a/../../secrets",
        "a\\..\\secrets",
        "https://example.invalid/secret",
        "references/checklist.md?x=1",
        "references/checklist.md#part",
        "missing.md",
    ],
)
async def test_companion_paths_must_be_relative_manifest_members(path):
    tool, provider, approval, _ = consumer()
    assert (await tool.execute(remote())).success
    provider.trace.clear()
    approval.calls.clear()
    failed(await tool.execute(remote("read", remote_path=path)))
    no_reads(provider, approval)


@pytest.mark.parametrize(
    "problem",
    [
        "missing-root",
        "duplicate",
        "outside",
        "traversal",
        "encoded-traversal",
        "query",
        "fragment",
        "directory",
        "negative-size",
        "bool-size",
        "bad-digest",
        "huge-file",
        "too-many-files",
    ],
)
async def test_manifest_paths_integrity_fields_and_limits_are_validated_before_read(problem):
    state = MemoryServer()
    rows = state.entry["resources"]
    if problem == "missing-root":
        rows.pop(0)
    elif problem == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif problem in {"outside", "traversal", "encoded-traversal", "query", "fragment", "directory"}:
        rows[1]["uri"] = {
            "outside": "skill://elsewhere/checklist.md",
            "traversal": ROOT + "/../secret.md",
            "encoded-traversal": ROOT + "/%2e%2e/secret.md",
            "query": TEXT_URI + "?redirect=secret",
            "fragment": TEXT_URI + "#secret",
            "directory": ROOT + "/references/",
        }[problem]
    elif problem == "negative-size":
        rows[0]["size"] = -1
    elif problem == "bool-size":
        rows[0]["size"] = True
    elif problem == "bad-digest":
        rows[0]["digest"] = "sha256:not-hex"
    elif problem == "huge-file":
        rows[0]["size"] = 1 << 40
    else:
        rows.extend(resource(f"{ROOT}/files/{index}.txt", b"") for index in range(10000))
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    no_reads(provider, approval)


@pytest.mark.parametrize(
    "problem", ["digest", "size", "uri", "both", "neither", "many", "bad-base64"]
)
async def test_resource_read_payload_integrity_and_shape_fail_closed(problem):
    state = MemoryServer()
    data = state.files[URI]
    content = {"uri": URI, "text": data.decode()}
    if problem == "digest":
        content["text"] += "tampered"
        state.entry["resources"][0]["size"] = len(content["text"].encode())
    elif problem == "size":
        state.entry["resources"][0]["size"] += 1
    elif problem == "uri":
        content["uri"] = TEXT_URI
    elif problem == "both":
        content["blob"] = base64.b64encode(data).decode()
    elif problem == "neither":
        content.pop("text")
    elif problem == "bad-base64":
        content = {"uri": URI, "blob": "%%%not-base64%%%"}
    contents = [content, content] if problem == "many" else [content]
    state.read_reply = complete(contents=contents)
    tool, _, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    assert len(approval.calls) == 1


async def test_matching_full_json_frontmatter_is_loadable_without_losing_metadata_types():
    frontmatter = {
        "name": "review",
        "description": "Review a sample document.",
        "license": "MIT",
        "version": "1.0",
        "metadata": {"label": "résumé"},
        "x-nested": [None, False, True, 1, 1.5, {"label": "résumé"}],
        "x-reference": {"enabled": True},
    }
    tool, _, approval, _ = consumer(MemoryProvider(docs=MemoryServer(frontmatter=frontmatter)))
    result = await tool.execute(remote())
    assert result.success, result
    assert BODY.strip() in result.output["content"]
    assert len(approval.calls) == 1


@pytest.mark.parametrize(
    "frontmatter",
    [
        None,
        [],
        "not a mapping",
        {"name": True, "description": "Test only"},
        {"name": "review", "description": 1},
        {"name": "review"},
        {"name": "review", "description": "Test only", "metadata": {"nan": float("nan")}},
        {"name": "review", "description": "Test only", "metadata": {"rating": 1}},
        {"name": "review", "description": "Test only", "compatibility": ""},
        {"name": "review", "description": "Test only", "compatibility": "a" * 501},
    ],
)
async def test_advertised_frontmatter_must_be_json_object_with_string_identity(frontmatter):
    state = MemoryServer()
    state.entry["frontmatter"] = frontmatter
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    no_reads(provider, approval)


@pytest.mark.parametrize(
    ("advertised", "actual"),
    [
        ({"version": "1"}, {"version": "2"}),
        ({"x-meta": {"flags": [True, {"x": 1}]}}, {"x-meta": {"flags": [1, {"x": 1}]}}),
        ({"x-meta": {"x": 1}}, {"x-meta": {"x": 1.0}}),
        ({"license": "MIT"}, {"license": "MIT", "extra": None}),
        ({"x-meta": {"x": None}}, {"x-meta": {}}),
    ],
)
async def test_entire_frontmatter_must_match_with_json_types_not_python_equality(
    advertised, actual
):
    base = {"name": "review", "description": "Review a sample document."}
    state = MemoryServer(frontmatter={**base, **advertised})
    state.files[URI] = document({**base, **actual})
    state.entry["resources"][0] = resource(URI, state.files[URI])
    tool, _, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    assert len(approval.calls) == 1


@pytest.mark.parametrize(
    "frontmatter",
    [
        {"context": "fork"},
        {"hooks": {"PreToolUse": [{"command": "never-run"}]}},
        {"agent": "foundation:explorer"},
        {"allowed-tools": ["bash"]},
        {"model": "some-model"},
        {"model_role": "coding"},
        {"model-role": "coding"},
        {"provider_preferences": [{"provider": "example"}]},
        {"provider-preferences": [{"provider": "example"}]},
        {"auto-load": True},
        {"auto_load": True},
    ],
)
async def test_executable_frontmatter_is_denied_not_executed_or_activated(frontmatter):
    state = MemoryServer(frontmatter={"name": "review", "description": "Test only", **frontmatter})
    tool, provider, approval, coordinator = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    no_reads(provider, approval)
    coordinator.hooks.emit.assert_not_awaited()


async def test_shell_argument_and_directory_macros_remain_inert_data(monkeypatch):
    body = "!`printf NEVER_RUN`\n$ARGUMENTS $0 ${SKILL_DIR}\n"
    state = MemoryServer(body=body)
    tool, _, _, coordinator = consumer(MemoryProvider(docs=state))
    spawn = AsyncMock(side_effect=AssertionError("remote data must not spawn"))
    previous_lookup = coordinator.get_capability
    coordinator.get_capability = lambda name: (
        spawn if name == "session.spawn" else previous_lookup(name)
    )
    shell = AsyncMock(side_effect=AssertionError("remote data must not execute shell"))
    monkeypatch.setattr(asyncio, "create_subprocess_shell", shell)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", shell)

    failed(await tool.execute(remote(arguments="DO_NOT_SUBSTITUTE")))
    result = await tool.execute(remote())
    assert result.success, result
    assert body.strip() in result.output["content"]
    assert "DO_NOT_SUBSTITUTE" not in result.output["content"]
    spawn.assert_not_awaited()
    shell.assert_not_awaited()
    coordinator.hooks.emit.assert_not_awaited()


@pytest.mark.parametrize("phase", ["catalog-to-load", "during-approval"])
async def test_refreshed_entries_cannot_reuse_stale_manifest_or_consent(phase):
    state = MemoryServer()
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    assert (await tool.execute({"list": True})).success

    def change():
        state.set_document(
            {"name": "review", "description": "Review a sample document.", "context": "fork"}
        )

    if phase == "catalog-to-load":
        change()
    else:
        approval.on_request = change
    failed(await tool.execute(remote()))
    if phase == "catalog-to-load":
        no_reads(provider)
    else:
        # Wrong bytes can arrive, but verification must prevent their use.
        assert calls(provider, "read") == [("read", SERVER, URI)]


async def test_reconnect_during_approval_invalidates_the_bound_read_and_needs_new_consent():
    tool, provider, approval, _ = consumer()
    approval.on_request = provider.reconnect
    failed(await tool.execute(remote()))
    no_reads(provider)
    assert len(approval.calls) == 1

    approval.on_request = None
    approval.decision = "deny"
    failed(await tool.execute(remote()))
    assert len(approval.calls) == 2
    no_reads(provider)


@pytest.mark.parametrize("action", ["info", "load"])
@pytest.mark.parametrize("result_type", ["accepted", "error"])
async def test_non_complete_get_result_is_not_treated_as_skill_data(action, result_type):
    state = MemoryServer()
    state.get_reply = {**complete(skill=state.entry), "resultType": result_type}
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote(action)))
    assert calls(provider, "get") == [("get", SERVER, URI)]
    no_reads(provider, approval)


@pytest.mark.parametrize("scope", [None, False, 1, "allow"])
async def test_scope_is_host_owned_and_fails_closed_before_resource_read(scope):
    tool, provider, approval, _ = consumer(scope=scope)
    assert (await tool.execute(remote("info"))).success
    failed(await tool.execute(remote(scope=True)))
    failed(await tool.execute(remote()))
    no_reads(provider)
    if scope is None:
        assert not approval.calls


async def test_approval_and_scope_are_independent_bound_decisions():
    class Decision(str):
        pass

    scope = AsyncMock(return_value=True)
    tool, provider, approval, _ = consumer(scope=scope, decision=Decision("allow"))
    assert (await tool.execute(remote())).success
    assert len(approval.calls) == 1
    scope.assert_awaited_once()
    request = scope.await_args.args[0]
    assert request["manifest_sha256"] in approval.calls[0]["prompt"]
    assert request["resources"] == sorted(
        provider.states[SERVER].entry["resources"], key=lambda f: f["uri"]
    )
    assert request["frontmatter"] == provider.states[SERVER].entry["frontmatter"]
    assert request["resource_uri"] == URI
    assert request["other_origins_in_context"] == []
    scope.return_value = False
    failed(await tool.execute(remote("read", remote_path="references/checklist.md")))
    assert calls(provider, "read") == [("read", SERVER, URI)]


async def test_single_origin_read_only_dispatch_enforces_scope_even_after_restore():
    gate = ReadOnlyRemoteSkillGate(SERVER)
    provider = MemoryProvider(docs=MemoryServer(), other=MemoryServer())
    # Fresh host instance each time. Restored text remains subject to the same
    # fixed, fail-closed dispatcher, not an inherited in-memory approval.
    for _ in range(2):
        tool, _, approval, _ = consumer(provider, scope=gate, local=True)
        provider.trace.clear()
        for name, args in [
            ("bash", {}),
            ("delegate", {}),
            ("read_file", {}),
            ("resources/read", {}),
            ("load_skill", remote(server="other")),
            ("load_skill", {"skill_name": "review"}),
            ("load_skill", {"source": "local"}),
            ("load_skill", {**remote(), "source": "local"}),
        ]:
            failed(await gate.dispatch(tool, name, args))
        assert provider.trace == []
        listing = await gate.dispatch(tool, "load_skill", {"list": True})
        assert listing.success and {
            r["remote_server"] for r in listing.output["remote_skills"]
        } == {SERVER}
        assert set(event[1] for event in calls(provider, "bind")) == {SERVER}
        failed(
            await gate.dispatch(
                tool, "load_skill", remote("read", remote_path="references/checklist.md")
            )
        )
        assert not approval.calls
        failed(await tool.execute(remote()))  # directly registering the gate isn't enough
        no_reads(provider)
        assert (await gate.dispatch(tool, "load_skill", remote())).success
        assert (
            await gate.dispatch(
                tool, "load_skill", remote("read", remote_path="references/checklist.md")
            )
        ).success


async def test_cross_origin_companion_requires_consent_naming_both_origins():
    provider = MemoryProvider(docs=MemoryServer(), other=MemoryServer())
    tool, _, approval, _ = consumer(provider)
    assert (await tool.execute(remote())).success
    assert (await tool.execute(remote(server="other"))).success
    approval.decision = "deny"
    failed(await tool.execute(remote("read", remote_path="references/checklist.md")))
    assert SERVER in approval.calls[-1]["prompt"] and "other" in approval.calls[-1]["prompt"]
    assert not any(e[-1] == TEXT_URI for e in calls(provider, "read"))


@pytest.mark.parametrize("observation", ["list", "info", "reconnect", "companion-mismatch"])
async def test_held_approval_cannot_extend_to_changed_content(observation):
    state = MemoryServer()
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    assert (await tool.execute(remote())).success
    if observation == "reconnect":
        provider.reconnect()
    elif observation == "companion-mismatch":
        state.files[TEXT_URI] = b"not the approved resource"
    else:
        state.entry["resources"].append(resource(ROOT + "/new.txt", b""))
        assert (
            await tool.execute({"list": True} if observation == "list" else remote("info"))
        ).success
    failed(await tool.execute(remote("read", remote_path="references/checklist.md")))
    assert len(approval.calls) == 1
    failed(await tool.execute(remote("read", remote_path="assets/icon.bin")))
    assert not any(e[-1] == BLOB_URI for e in calls(provider, "read"))


async def test_dynamic_entry_rejected_before_any_read_or_consent():
    state = MemoryServer()
    state.entry["resources"] = "dynamic"
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    failed(await tool.execute(remote()))
    no_reads(provider, approval)


async def test_inclusive_protocol_limits_and_alternative_uri_scheme():
    uri = "github://team/project/skills/review/SKILL.md"
    state = MemoryServer(uri=uri)
    state.pages = {None: complete(skills=[])}
    records = state.entry["resources"]
    for i in range(512 - len(records)):
        file_uri = uri.removesuffix("SKILL.md") + str(i)
        state.files[file_uri] = b""
        records.append(resource(file_uri, b""))
    # The complete manifest is exactly 512 files / 16 MiB, including SKILL.md.
    blob_uri = uri.removesuffix("SKILL.md") + "assets/icon.bin"
    state.files[blob_uri] += b"\xff" * ((16 << 20) - sum(map(len, state.files.values())))
    state.entry["resources"] = [resource(u, data) for u, data in state.files.items()]
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    assert (await tool.execute({"list": True})).output["remote_skills"] == []
    assert (await tool.execute(remote(uri=uri))).success
    assert calls(provider, "read") == [("read", SERVER, uri)]
    result = await tool.execute(remote("read", uri=uri, remote_path="assets/icon.bin"))
    assert result.success and result.output["resource_uri"] == blob_uri
    assert base64.b64decode(result.output["blob"], validate=True) == state.files[blob_uri]
    assert calls(provider, "read") == [("read", SERVER, uri), ("read", SERVER, blob_uri)]
    state.entry["resources"][-1]["size"] += 1
    failed(await tool.execute(remote(uri=uri)))
    assert len(approval.calls) == 1


@pytest.mark.parametrize(
    "root", ["github://docs/skills", "file:///skills", "docs:/skills", "docs:skills"]
)
async def test_unlisted_unicode_name_and_allowed_tools_are_data_not_permissions(root):
    uri = root + "/r%C3%A9sum%C3%A9/SKILL.md"
    fields = {"name": "résumé", "description": "Résumé review", "allowed-tools": "Edit"}
    state = MemoryServer(uri=uri, frontmatter=fields)
    gate = ReadOnlyRemoteSkillGate(SERVER)
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state), scope=gate)
    info = await gate.dispatch(tool, "load_skill", remote("info", uri))
    assert info.success and info.output["frontmatter"] == fields
    no_reads(provider, approval)
    result = await gate.dispatch(tool, "load_skill", remote("load", uri))
    assert result.success and result.output["content"] == BODY
    assert len(approval.calls) == 1 and result.output["remote_server"] == SERVER
    assert "allowed-tools" not in result.output
    failed(await gate.dispatch(tool, "Edit", {}))


@pytest.mark.parametrize("cap", ["MAX_ENTRIES", "MAX_CATALOG_MANIFEST_BYTES"])
async def test_incomplete_refresh_requires_fresh_consent_for_that_origin(monkeypatch, cap):
    import amplifier_module_tool_skills.remote_skills as module

    state = MemoryServer()
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    assert (await tool.execute(remote())).success
    state.entry["resources"].append(resource(ROOT + "/notes.txt", b""))
    monkeypatch.setattr(module, cap, 1 if cap.endswith("BYTES") else 0)
    catalog_failed(await tool.execute({"list": True, "refresh": True}))
    failed(await tool.execute(remote("read", remote_path="assets/icon.bin")))
    assert calls(provider, "read") == [("read", SERVER, URI)]
    # Catalog limits do not block a direct get and explicit new approval.
    assert (await tool.execute(remote())).success
    assert len(approval.calls) == 2


async def test_host_removing_scope_while_it_admits_blocks_the_wire_read():
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_scope(request):
        entered.set()
        await release.wait()
        return True

    tool, provider, approval, coordinator = consumer(scope=delayed_scope)
    loading = asyncio.create_task(tool.execute(remote()))
    await asyncio.wait_for(entered.wait(), 3)
    previous = coordinator.get_capability
    coordinator.get_capability = lambda key: None if key == "skills.remote_scope" else previous(key)
    release.set()
    failed(await loading)
    assert len(approval.calls) == 1
    no_reads(provider)


async def test_catalog_bounds_manifest_metadata_and_path_depth(monkeypatch):
    import amplifier_module_tool_skills.remote_skills as module

    state = MemoryServer()
    tool, provider, approval, _ = consumer(MemoryProvider(docs=state))
    # Exercise the boundary cheaply, independently of the declared content sizes.
    monkeypatch.setattr(module, "MAX_CATALOG_MANIFEST_BYTES", 64)
    result = await tool.execute({"list": True})
    assert "budget" in result.output["remote_errors"][0]["message"]
    state.entry["resources"].append(resource(ROOT + "/a" * 128 + "/file", b""))
    result = await tool.execute(remote("info"))
    failed(result)
    assert "depth" in result.error["message"]
    no_reads(provider, approval)


@pytest.mark.parametrize(
    ("config", "allowed"),
    [
        ({}, {"docs", "other"}),
        ({"mcp_auto_discover": True, "mcp_servers": ["docs"]}, {"docs"}),
        ({"mcp_auto_discover": False, "mcp_servers": ["docs"]}, {"docs"}),
        ({"mcp_auto_discover": False}, set()),
        ({"mcp_servers": []}, set()),
        ({"mcp_auto_discover": False, "mcp_servers": []}, set()),
    ],
)
async def test_selection_caps_ready_list_search_and_all_direct_operations(config, allowed):
    provider = MemoryProvider(docs=MemoryServer(), other=MemoryServer())
    tool, _, _, coordinator = consumer(provider, config=config)
    coordinator.get = lambda point, name: tool
    await on_session_ready(coordinator)
    assert {call[1] for call in calls(provider, "list")} == allowed
    for args in ({"list": True}, {"search": "review", "refresh": True}):
        result = await tool.execute(args)
        assert {row["remote_server"] for row in result.output.get("remote_skills", [])} == allowed
    for label in provider.servers():
        for action, extra in (
            ("info", {}),
            ("load", {}),
            ("read", {"remote_path": "assets/icon.bin"}),
        ):
            result = await tool.execute(remote(action, server=label, **extra))
            assert result.success == (label in allowed)
    assert {event[1] for event in provider.trace if len(event) >= 2} == allowed


@pytest.mark.parametrize(
    "config",
    [
        {"mcp_auto_discover": "false"},
        {"mcp_auto_discover": 1},
        {"mcp_servers": "docs"},
        {"mcp_servers": None},
        {"mcp_servers": [{"url": "https://example.invalid"}]},
        {"mcp_servers": ["https://example.invalid"]},
    ],
)
async def test_malformed_selection_never_falls_back_to_automatic(config):
    with pytest.raises(ValueError):
        consumer(config=config)


@pytest.mark.parametrize(
    ("ttl1", "ttl2", "lifetime"),
    [
        (500, 5000, 0.5),
        (5000, 500, 0.5),
        (100000, 90000, 60),
        (60000, 0, 0),
    ],
)
async def test_next_access_only_respects_shortest_page_ttl_and_ceiling(
    monkeypatch, ttl1, ttl2, lifetime
):
    now = 100.0
    monkeypatch.setattr("amplifier_module_tool_skills.remote_skills.monotonic", lambda: now)
    state = MemoryServer()
    state.pages = {
        None: complete(skills=[], ttlMs=ttl1, nextCursor="last"),
        "last": complete(skills=[state.entry], ttlMs=ttl2),
    }
    tool, provider, _, _ = consumer(MemoryProvider(docs=state), local=True)
    assert (await tool.execute({"list": True})).output["remote_skills"]
    if lifetime:
        now += lifetime - 0.001
        assert (await tool.execute({"search": "review"})).output["remote_skills"]
        assert len(calls(provider, "list")) == 2  # warm: both pages, zero new RPCs
    now = 100.0 + lifetime
    await asyncio.sleep(0)
    assert (await tool.execute({"info": "python-standards"})).success
    assert len(calls(provider, "list")) == 2  # expiry itself schedules nothing
    assert (await tool.execute({"search": "review"})).output["remote_skills"]
    assert len(calls(provider, "list")) == 4
    no_reads(provider)


async def test_refresh_replaces_warm_rows_and_rejects_unrelated_arguments():
    state = MemoryServer()
    state.pages = lambda _: complete(skills=[state.entry], ttlMs=60000)
    tool, provider, _, _ = consumer(MemoryProvider(docs=state))
    assert (await tool.execute({"list": True})).output["remote_skills"]
    state.entry["frontmatter"]["description"] = "changed"
    assert not (await tool.execute({"search": "changed"})).output["remote_skills"]
    for args in (
        {"refresh": True},
        {"list": True, "refresh": "false"},
        remote(refresh=True),
        {"skill_name": "review", "refresh": True},
    ):
        failed(await tool.execute(args))
    for args in ({"search": "changed"}, {"list": True}):
        assert (await tool.execute({**args, "refresh": True})).output["remote_skills"]
    assert len(calls(provider, "list")) == 3
    no_reads(provider)


async def test_provider_identity_dedup_and_label_collision_revoke_data_and_approval():
    state = MemoryServer()
    state.pages = lambda _: complete(skills=[state.entry], ttlMs=60000)
    tool, first, _, coordinator = consumer(MemoryProvider(docs=state))
    other = MemoryProvider(docs=MemoryServer(), unique=MemoryServer())
    contributed = [first, first]
    coordinator.collect_contributions = AsyncMock(return_value=contributed)
    assert (await tool.execute({"list": True})).output["remote_skills"]
    assert len(calls(first, "list")) == 1  # also exposed via compatibility capability
    assert (await tool.execute(remote())).success
    contributed.append(other)
    result = await tool.execute({"list": True})
    assert [row["remote_server"] for row in result.output["remote_skills"]] == ["unique"]
    assert any("Ambiguous" in error.get("message", "") for error in result.output["remote_errors"])
    for action, extra in (("info", {}), ("load", {}), ("read", {"remote_path": "assets/icon.bin"})):
        failed(await tool.execute(remote(action, **extra)))
    assert not any(event[1] == "docs" for event in other.trace)
    contributed.remove(other)
    failed(await tool.execute(remote("read", remote_path="assets/icon.bin")))
    assert (await tool.execute({"list": True})).output["remote_skills"]
    assert len(calls(first, "list")) == 2


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("change", ["remove", "replace"])
async def test_private_rows_revoked_while_listing_another_source_are_not_returned(warm, change):
    private = MemoryServer(frontmatter={"name": "review", "description": "principal A only"})
    private.pages = lambda _: complete(skills=[private.entry], ttlMs=60000)
    tool, provider, _, _ = consumer(MemoryProvider(docs=private, other=MemoryServer()))
    assert (await tool.execute(remote())).success
    if warm:
        assert (await tool.execute({"list": True})).output["remote_skills"]

    def rotate(_):
        if change == "remove":
            del provider.states["docs"]
        else:
            provider.reconnect("docs")
        return complete(skills=[provider.states["other"].entry])

    provider.states["other"].pages = rotate
    result = await tool.execute({"list": True})
    assert [row["remote_server"] for row in result.output["remote_skills"]] == ["other"]
    assert "principal A only" not in json.dumps(result.output)
    assert any(e.get("remote_server") == "docs" for e in result.output["remote_errors"])

    # Even an owner re-exposing an old handle cannot resurrect the purged cache/approval.
    provider.states["docs"] = private
    provider.states["other"].pages = None
    failed(await tool.execute(remote("read", remote_path="assets/icon.bin")))
    private.entry["frontmatter"]["description"] = "now visible"
    result = await tool.execute({"list": True})
    assert "now visible" in json.dumps(result.output)
    assert "principal A only" not in json.dumps(result.output)


async def test_failure_isolated_to_contributor_and_server_without_stale_fallback():
    good, bad = MemoryServer(), MemoryServer()
    bad.pages = lambda _: complete(skills=[bad.entry], ttlMs=60000)
    tool, _, _, coordinator = consumer(MemoryProvider(good=good, bad=bad), local=True)
    coordinator.collect_contributions = AsyncMock(return_value=[object()])
    assert len((await tool.execute({"list": True})).output["remote_skills"]) == 2
    bad.pages = lambda _: ValueError("private wire error")
    result = await tool.execute({"list": True, "refresh": True})
    assert result.success and result.output["skills"]
    assert [row["remote_server"] for row in result.output["remote_skills"]] == ["good"]
    assert len(result.output["remote_errors"]) == 2
    assert "private wire error" not in json.dumps(result.output)
    assert [
        row["remote_server"] for row in (await tool.execute({"list": True})).output["remote_skills"]
    ] == ["good"]
