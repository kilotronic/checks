"""The one-repository layout: each tool in its own folder, one hook manifest, one package for the hooks."""

from __future__ import annotations

import json
import re
import runpy
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = [
    "lint",
    "git-identity",
    "secret-scan",
    "data-leak-check",
    "vendored-license-check",
    "dependency-license-check",
    "red-on-logic",
]
MANIFEST = (ROOT / ".pre-commit-hooks.yaml").read_text()


def scripts(pyproject: Path) -> dict[str, str]:
    return tomllib.loads(pyproject.read_text()).get("project", {}).get("scripts", {})


def hooks() -> list[dict[str, str]]:
    """Each hook in the manifest as its top-level keys, with the tool heading it sits under."""
    found, tool = [], None
    for line in MANIFEST.splitlines():
        if m := re.match(r"# === (\S+)$", line):
            tool = m.group(1)
        elif m := re.match(r"- id: (\S+)$", line):
            found.append({"id": m.group(1), "tool": tool})
        elif found and (m := re.match(r"  (\w+): (.*)$", line)):
            found[-1][m.group(1)] = m.group(2)
    return found


def test_each_tool_is_a_folder_with_its_action() -> None:
    for tool in TOOLS:
        assert (ROOT / tool / "action.yml").is_file(), tool


def test_hook_ids_are_unique() -> None:
    ids = [h["id"] for h in hooks()]
    assert len(ids) == 33
    assert len(ids) == len(set(ids))


def test_every_hook_sits_under_a_tool_heading() -> None:
    assert {h["tool"] for h in hooks()} <= set(TOOLS)
    assert all(h["tool"] for h in hooks())


def test_script_hooks_run_a_file_in_their_tools_folder() -> None:
    for h in hooks():
        if h["language"] == "script":
            path = h["entry"].split()[0]
            assert path.startswith(f"{h['tool']}/"), h["id"]
            assert (ROOT / path).is_file(), h["id"]


def test_the_root_package_carries_every_hook_tools_commands() -> None:
    union: dict[str, str] = {}
    for tool in TOOLS:
        own = ROOT / tool / "pyproject.toml"
        if (
            tool != "red-on-logic" and own.is_file()
        ):  # red-on-logic is an Action only, with no hook
            union |= scripts(own)
    assert scripts(ROOT / "pyproject.toml") == union


def test_python_and_node_hooks_run_a_command_the_root_installs() -> None:
    own = set(scripts(ROOT / "pyproject.toml"))
    own |= set(json.loads((ROOT / "package.json").read_text())["bin"])
    for h in hooks():
        command = h["entry"].split()[0]
        if h["language"] in ("python", "node") and "additional_dependencies" not in h:
            assert command in own, h["id"]


def test_the_root_package_names_each_tool_package_that_exists() -> None:
    wheel = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"][
        "build"
    ]["targets"]["wheel"]
    for path in wheel["packages"]:
        assert (ROOT / path / "__init__.py").is_file(), path


def test_no_action_writes_an_input_into_a_run_script() -> None:
    # An input is the caller's text; written into a run: script it becomes shell code. Pass it
    # through env: and use "$NAME".
    for tool in TOOLS:
        action = (ROOT / tool / "action.yml").read_text()
        for n, line in enumerate(action.splitlines(), 1):
            stripped = line.strip()
            if "${{ inputs." in line and (
                stripped.startswith("run:") or not re.match(r"[\w-]+: ", stripped)
            ):
                raise AssertionError(f"{tool}/action.yml:{n}: {stripped}")


def test_lint_readme_states_the_versions_the_hooks_pin() -> None:
    # Renovate updates the manifest's pins; the README's table must follow, or it tells callers the wrong version.
    pins = dict(re.findall(r"([\w.-]+)(?:\[\w+\])?(?:==|@)(\d[\w.]*)", MANIFEST))
    table = re.findall(
        r"^\|[^|]+\| ([\w.-]+) (\d[\w.]*) +\|",
        (ROOT / "lint" / "README.md").read_text(),
        re.MULTILINE,
    )
    assert table, "no versions found in lint/README.md's table"
    for name, version in table:
        assert pins.get(name) == version, (
            f"lint/README.md says {name} {version}; the manifest pins {pins.get(name)}"
        )


def module(tool: str) -> dict:
    """A tool's check.py as a dict of its names, without installing the tool."""
    path = ROOT / tool / "src" / tool.replace("-", "_") / "check.py"
    return runpy.run_path(str(path), run_name=f"{tool}-check")


def test_a_license_allowed_for_a_vendored_file_is_allowed_for_a_dependency() -> None:
    vendored = module("vendored-license-check")["DEFAULT_ALLOWED_LICENSES"]
    assert set(vendored) <= module("dependency-license-check")["ALLOWED"]


def test_the_dependency_license_hook_runs_for_every_lock_file_the_check_knows() -> None:
    check = module("dependency-license-check")
    files = next(
        h["files"] for h in hooks() if h["id"] == "dependency-license-check"
    ).strip("'")
    patterned = {p.replace("*", "x") for p in check["UNREAD_PATTERNS"]}
    for name in {*check["READERS"], *check["UNREAD"], *patterned}:
        assert re.search(files, name) and re.search(files, f"sub/{name}"), name
    assert re.search(files, check["EXCEPTIONS"])
    assert not re.search(files, "docs/uv.lock.md")


def test_a_list_that_cannot_be_uploaded_does_not_fail_the_license_check() -> None:
    # The upload fails when the caller's GitHub storage allowance is used up, whatever the licenses are.
    action = (ROOT / "dependency-license-check" / "action.yml").read_text()
    steps = re.split(r"(?m)^    - name: ", action)[1:]
    uploads = [s for s in steps if "actions/upload-artifact@" in s]
    checks = [s for s in steps if "check.py" in s]
    assert len(uploads) == len(checks) == 1
    assert "      continue-on-error: true\n" in uploads[0]
    assert "continue-on-error" not in checks[0]
