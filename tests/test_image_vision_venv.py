"""Verify image-vision helper scripts store their venv outside SKILL_DIR."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = REPO_ROOT / "skills" / "image-vision"


def _make_fake_uv(bin_dir: Path) -> None:
    uv = bin_dir / "uv"
    uv.write_text(
        """#!/bin/bash
set -e
if [ "$1" = "venv" ]; then
    target="$2"
    mkdir -p "$target/bin"
    cat > "$target/bin/python" <<'PY'
#!/bin/bash
if [ "$1" = "--version" ]; then
    echo "Python 3.13.0"
    exit 0
fi
if [ "$1" = "-c" ]; then
    exit 0
fi
echo "RAN:$1:$2:$3"
PY
    chmod +x "$target/bin/python"
    exit 0
fi
if [ "$1" = "pip" ] && [ "$2" = "install" ]; then
    # Must explicitly target the venv python, never rely on cwd being SKILL_DIR.
    case "$*" in
        *"--python "*) exit 0 ;;
        *) echo "missing --python" >&2; exit 2 ;;
    esac
fi
exit 0
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)


def _readonly_skill_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "ro-image-vision"
    shutil.copytree(SKILL_SRC, dest)
    # Remove write permissions on all files and directories to mimic immutable bundle storage.
    for path in sorted(dest.rglob("*"), reverse=True):
        mode = path.stat().st_mode
        path.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    dest.chmod(dest.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    return dest


def _restore_writable(root: Path) -> None:
    if not root.exists():
        return
    root.chmod(root.stat().st_mode | stat.S_IWUSR)
    for path in root.rglob("*"):
        path.chmod(path.stat().st_mode | stat.S_IWUSR)


@pytest.mark.parametrize("script", ["vision-analyze.sh", "vision-analyze-robust.sh"])
def test_image_vision_creates_venv_in_amplifier_home_cache_not_skill_dir(tmp_path, script):
    ro_skill = _readonly_skill_copy(tmp_path)
    try:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _make_fake_uv(bin_dir)

        amp_home = tmp_path / "amp_home"
        work_dir = tmp_path / "caller_cwd"
        work_dir.mkdir()
        img = work_dir / "shot.png"
        img.write_bytes(b"PNG")

        env = {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(tmp_path / "home"),
            "AMPLIFIER_HOME": str(amp_home),
            "ANTHROPIC_API_KEY": "test-key",
        }
        cmd = (
            [str(ro_skill / script), "anthropic", "shot.png", "describe"]
            if script == "vision-analyze.sh"
            else [str(ro_skill / script), "shot.png", "describe", "10"]
        )
        res = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert (amp_home / "cache" / "image-vision" / ".venv" / "bin" / "python").is_file()
        assert not (ro_skill / ".venv").exists()
        assert "RAN:" in res.stdout and "shot.png" in res.stdout

        health = subprocess.run(
            [str(ro_skill / "health-check.sh")],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert health.returncode == 0, health.stdout + health.stderr
        assert "Status: ✓ READY" in health.stdout
    finally:
        _restore_writable(ro_skill)
