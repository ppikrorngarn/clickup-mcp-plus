"""requirements.txt must list exactly the dependencies in server.py's script header."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _header_deps() -> list[str]:
    text = (ROOT / "server.py").read_text(encoding="utf-8")
    block = re.search(r"^# /// script\n(.*?)^# ///$", text, re.MULTILINE | re.DOTALL)
    assert block, "server.py has no '# /// script' header"
    deps = re.search(r"dependencies = \[(.*?)\]", block.group(1), re.DOTALL)
    assert deps, "the script header has no dependencies list"
    return re.findall(r'"([^"]+)"', deps.group(1))


def _requirements() -> list[str]:
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def test_requirements_match_the_script_header():
    header = _header_deps()
    assert header, "no dependencies found in the script header"
    assert sorted(_requirements()) == sorted(header)
