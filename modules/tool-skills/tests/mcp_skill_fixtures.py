"""Reusable official Skills Beta payloads for loader and native wire tests."""

import base64
import hashlib

import yaml


def complete(**fields):
    return {"resultType": "complete", "ttlMs": 300_000, "cacheScope": "private", **fields}


def skill_fixture(uri="skill://demo/SKILL.md", *, frontmatter=None, body=None, companions=None):
    """Return (wire Skill, {resource URI: raw bytes}); no network or file writes."""
    frontmatter = frontmatter or {"name": "demo", "description": "Read the demo's references"}
    body = body or "# Demo\nRead references/help.md.\n"
    text = "---\n" + yaml.safe_dump(frontmatter, sort_keys=False) + "---\n" + body
    files = {uri: text.encode("utf-8")}
    root = uri[:-len("/SKILL.md")]
    for path, data in (companions or {"references/help.md": b"Helpful reference\n"}).items():
        files[root + "/" + path] = data
    entry = {
        "uri": uri,
        "frontmatter": frontmatter,
        "resources": [
            {"uri": resource, "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "size": len(data)}
            for resource, data in files.items()
        ],
    }
    return entry, files


def read_result(uri, data, *, binary=False):
    if binary:
        content = {"uri": uri, "blob": base64.b64encode(data).decode("ascii"),
                   "mimeType": "application/octet-stream"}
    else:
        content = {"uri": uri, "text": data.decode("utf-8"), "mimeType": "text/markdown"}
    return complete(contents=[content])