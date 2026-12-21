# Copyright (c) 2026 Kilotronic LLC.
# SPDX-License-Identifier: MIT
"""Refuse a dependency whose license is not on the allowed list, and write the inventory of every dependency.

Reads every lock file git tracks in the repository: uv.lock (Python), package-lock.json (JavaScript), renv.lock (R),
.terraform.lock.hcl (OpenTofu's and Terraform's providers) and Package.resolved (Swift). Where the license comes from:

- package-lock.json and renv.lock state each package's license themselves.
- uv.lock does not, so Google's deps.dev is asked for that exact version, then PyPI if deps.dev has no clear answer.
- known-licenses.toml, beside this file, states it for packages that publish no clear license.
- `[[known]]` in the checked repository's license-exceptions.toml states it for the rest, such as providers and Swift
  packages, whose lock files state none.
- license-exceptions.toml, in the checked repository, allows a package whose license is not on the list, with the
  reason. It names the license, so the exception stops counting if the package changes its license. Its `ours` names
  the repository's own organizations, whose code is not a third party's.

Anything it cannot read or identify fails: a lock file of a kind in UNREAD, a lock file with nothing in it, a package
with no license. Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import http.client
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXCEPTIONS = "license-exceptions.toml"
TOOL = "dependency-license-check"

# Licenses that ask nothing beyond keeping the notice. MPL-2.0 is the one that asks more: changes to its own files
# must be shared, which using a package unmodified never triggers. No GPL, LGPL or AGPL. Holds every license vendored-license-check
# allows by default (tests/test_layout.py).
ALLOWED = {
    "0BSD",
    "Apache-2.0",
    "BlueOak-1.0.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "BSL-1.0",
    "CC0-1.0",
    "ISC",
    "MIT",
    "MIT-0",
    "MPL-2.0",
    "OFL-1.1",
    "PSF-2.0",
    "Python-2.0",
    "Unicode-3.0",
    "Unlicense",
    "Zlib",
    "ZPL-2.1",
}
# What may follow WITH after one of them: SPDX exceptions, which only add permission. Other words can add a restriction.
ALLOWED_WITH = {"llvm-exception", "swift-exception"}
ALLOWED_IDS = {name.lower() for name in ALLOWED}  # SPDX ids ignore case

# Lock files it has no reader for: found, they fail, so a new one is never skipped unseen.
UNREAD = {
    "bun.lock",
    "bun.lockb",
    "Cargo.lock",
    "Cartfile.resolved",
    "composer.lock",
    "conda-lock.yml",
    "deno.lock",
    "Gemfile.lock",
    "go.sum",
    "gradle.lockfile",
    "mix.lock",
    "npm-shrinkwrap.json",
    "packages.lock.json",
    "pdm.lock",
    "Pipfile.lock",
    "pixi.lock",
    "pnpm-lock.yaml",
    "Podfile.lock",
    "poetry.lock",
    "pubspec.lock",
    "pylock.toml",
    "yarn.lock",
}
# The same, for names that hold a script's or a group's own name.
UNREAD_PATTERNS = {"*.py.lock", "pylock.*.toml"}
PUBLIC_PROVIDERS = {"registry.opentofu.org", "registry.terraform.io"}


class Problem(Exception):
    """The check cannot do its work; the message says why."""


@dataclass
class Package:
    ecosystem: str
    name: str
    version: str
    lock: str
    license: str = ""  # as an SPDX expression; empty when unknown
    source: str = ""  # who said what the license is; "not public" is never looked up
    url: str = ""
    allowed_by: str = ""  # "list", or the reason of the exception


# --- license expressions ---------------------------------------------------------------------------------------


def allowed(expression: str) -> bool:
    """Whether an SPDX expression can be met with allowed licenses alone: any side of OR, every side of AND."""
    tokens = re.findall(r"[()]|[^\s()]+", expression)
    at = 0

    def take_or() -> bool:
        nonlocal at
        result = take_and()
        while at < len(tokens) and tokens[at].upper() == "OR":
            at += 1
            result = take_and() or result
        return result

    def take_and() -> bool:
        nonlocal at
        result = take_one()
        while at < len(tokens) and tokens[at].upper() == "AND":
            at += 1
            result = take_one() and result
        return result

    def take_one() -> bool:
        nonlocal at
        if (
            at >= len(tokens)
            or tokens[at] == ")"
            or tokens[at].upper() in {"AND", "OR", "WITH"}
        ):
            raise ValueError(expression)
        token = tokens[at]
        at += 1
        if token == "(":
            result = take_or()
            if at >= len(tokens) or tokens[at] != ")":
                raise ValueError(expression)
            at += 1
            return result
        if at < len(tokens) and tokens[at].upper() == "WITH":
            if at + 1 >= len(tokens) or tokens[at + 1] in {"(", ")"}:
                raise ValueError(expression)
            at += 2
            if tokens[at - 1].lower() not in ALLOWED_WITH:
                return False
        return token.lower() in ALLOWED_IDS

    try:
        result = take_or()
    except ValueError:
        return False
    return result and at == len(tokens)


R_NAMES = {
    "Apache License (== 2.0)": "Apache-2.0",
    "Apache License 2.0": "Apache-2.0",
    "Apache License (>= 2)": "Apache-2.0",
    "Apache License (>= 2.0)": "Apache-2.0",
    "BSD_2_clause": "BSD-2-Clause",
    "BSD_3_clause": "BSD-3-Clause",
    "CC0": "CC0-1.0",
    "GPL-2": "GPL-2.0-only",
    "GPL-3": "GPL-3.0-only",
    "GPL (>= 2)": "GPL-2.0-or-later",
    "GPL (>= 3)": "GPL-3.0-or-later",
    "LGPL-2.1": "LGPL-2.1-only",
    "LGPL-3": "LGPL-3.0-only",
}


def from_r(text: str) -> str:
    """R's own way of writing a license, as SPDX. `+ file LICENSE` only names the copyright holder; `| file LICENSE`
    offers terms nobody has read, so it is left out. `file LICENSE` alone says nothing: unknown."""
    choices = []
    for choice in text.split("|"):
        name = re.sub(r"\s*\+\s*file LICEN[CS]E$", "", choice.strip())
        if name and not name.startswith("file "):
            choices.append(R_NAMES.get(name, name))
    return " OR ".join(choices)


# --- lock files ------------------------------------------------------------------------------------------------


def is_ours(location: str, ours: list[str]) -> bool:
    """Whether a package's git address is under one of `ours`, however the lock file writes it."""
    location = re.sub(r"^(git\+)?(ssh://)?(git@)?", "", location)
    location = re.sub(r"^(https://)?([^/:]+)[:/]", r"https://\2/", location)
    return any(location.lower().startswith(prefix.lower()) for prefix in ours)


def entries_in(data: dict, key: str, lock: str) -> list | dict:
    """What a lock file lists, our own code included. A file that lists nothing at all is not one we understand."""
    if not data.get(key):
        raise Problem(f"{lock}: no packages found in it")
    return data[key]


def read_uv(text: str, lock: str, ours: list[str]) -> list[Package]:
    found = []
    for entry in entries_in(tomllib.loads(text), "package", lock):
        source = entry.get("source", {})
        address = source.get("git") or source.get("url", "")
        if {"virtual", "editable", "directory"} & source.keys() or is_ours(
            address, ours
        ):
            continue  # our own code
        # Only PyPI's packages can be looked up by name: elsewhere the same name can be another package.
        public = source.get("registry", "").rstrip("/") == "https://pypi.org/simple"
        found.append(
            Package(
                "PyPI",
                entry["name"],
                entry.get("version", ""),
                lock,
                source="" if public else "not public",
                url=f"https://pypi.org/project/{entry['name']}/" if public else address,
            )
        )
    return found


def read_npm(text: str, lock: str, ours: list[str]) -> list[Package]:
    data = json.loads(text)
    if "packages" not in data:
        raise Problem(
            f"{lock}: an old package-lock.json without licenses; make it again with npm 7 or newer"
        )
    found = []
    for path, entry in entries_in(data, "packages", lock).items():
        resolved = entry.get("resolved", "")
        if "node_modules/" not in path or entry.get("link") or is_ours(resolved, ours):
            continue  # our own code
        name = entry.get("name") or path.rpartition("node_modules/")[2]
        stated = entry.get("license", "")
        stated = stated if isinstance(stated, str) else ""
        public = not resolved or resolved.startswith("https://registry.npmjs.org/")
        url = f"https://www.npmjs.com/package/{name}" if public else resolved
        source = "lock file" if stated or public else "not public"
        found.append(
            Package("npm", name, entry.get("version", ""), lock, stated, source, url)
        )
    return found


def read_renv(text: str, lock: str, ours: list[str]) -> list[Package]:
    found = []
    for name, entry in entries_in(json.loads(text), "Packages", lock).items():
        remote = entry.get("RemoteUrl", "")
        if entry.get("RemoteUsername") and entry.get("RemoteRepo"):
            host = entry.get("RemoteHost", "api.github.com").removeprefix("api.")
            remote = f"https://{host}/{entry['RemoteUsername']}/{entry['RemoteRepo']}"
        if is_ours(remote, ours):
            continue
        stated = from_r(entry.get("License", ""))
        found.append(
            Package(
                "CRAN",
                name,
                entry["Version"],
                lock,
                stated,
                "lock file" if stated or not remote else "not public",
                remote or f"https://cran.r-project.org/package={name}",
            )
        )
    return found


def read_tofu(text: str, lock: str, ours: list[str]) -> list[Package]:
    providers = re.findall(
        r'^provider "([^/"]+)/([^"]+)" \{\s*version\s*=\s*"([^"]+)"', text, re.MULTILINE
    )
    if not providers:
        raise Problem(f"{lock}: no packages found in it")
    found = []
    for host, name, version in providers:
        if host in PUBLIC_PROVIDERS:
            url = f"https://search.opentofu.org/provider/{name}"
            found.append(Package("OpenTofu", name, version, lock, url=url))
        else:  # the same name can be another provider there
            name = f"{host}/{name}"
            found.append(Package("OpenTofu", name, version, lock, source="not public"))
    return found


def read_swift(text: str, lock: str, ours: list[str]) -> list[Package]:
    data = json.loads(text)
    if "pins" not in data:
        raise Problem(
            f"{lock}: an old Package.resolved; make it again with Swift 5.6 or newer"
        )
    found = []
    for pin in entries_in(data, "pins", lock):
        url, state = pin.get("location", ""), pin["state"]
        if is_ours(url, ours):
            continue
        # One from a registry has no address, only an identity.
        name = url.removeprefix("https://github.com/").removesuffix(".git")
        name = name or pin["identity"]
        version = state.get("version") or state.get("revision", "")
        found.append(Package("SwiftPM", name, version, lock, url=url))
    return found


READERS = {
    "uv.lock": read_uv,
    "package-lock.json": read_npm,
    "renv.lock": read_renv,
    ".terraform.lock.hcl": read_tofu,
    "Package.resolved": read_swift,
}


def read_locks(root: Path, ours: list[str]) -> tuple[list[Package], int]:
    """Every third-party package, and how many lock files were read."""
    # In a container job the checkout belongs to another user, which git refuses unless told.
    safe = f"safe.directory={root.resolve()}"
    listed = subprocess.run(
        ["git", "-c", safe, "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode:
        raise Problem(f"git could not list the files: {listed.stderr.strip()}")
    files = [f for f in listed.stdout.split("\0") if f]
    unread = [
        f
        for f in files
        if Path(f).name in UNREAD
        or any(fnmatch.fnmatchcase(Path(f).name, p) for p in UNREAD_PATTERNS)
    ]
    if unread:
        raise Problem(
            f"cannot read this kind of lock file yet, add a reader for it: {', '.join(unread)}"
        )
    locks = [f for f in files if Path(f).name in READERS]
    if not locks:
        raise Problem("no lock file found")
    packages = []
    for lock in locks:
        packages += READERS[Path(lock).name](
            (root / lock).read_text("utf-8"), lock, ours
        )
    return packages, len(locks)


# --- looking up a Python package's license ---------------------------------------------------------------------


def fetch(url: str) -> dict:
    """The JSON at url; {} when the service does not know the package. An unreachable service fails after 4 tries."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "dependency-license-check"}
    )
    for wait in (1, 3, 9, None):
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return {}
            last: Exception = error
        except (OSError, ValueError, http.client.HTTPException) as error:
            last = error
        if wait is not None:
            time.sleep(wait)
    raise Problem(
        f"{urllib.parse.urlsplit(url).netloc} did not answer ({last}); run this job again"
    )


def look_up(package: Package) -> tuple[str, str]:
    """The license and who said so, or two empty strings."""
    name, version = (
        urllib.parse.quote(part, safe="") for part in (package.name, package.version)
    )
    stated = (
        fetch(
            f"https://api.deps.dev/v3/systems/pypi/packages/{name}/versions/{version}"
        ).get("licenses")
        or []
    )
    if stated and not {"non-standard", "UNKNOWN"} & set(stated):
        return " AND ".join(
            f"({s})" if " " in s and len(stated) > 1 else s for s in stated
        ), "deps.dev"
    # deps.dev is some hours behind a release.
    info = fetch(f"https://pypi.org/pypi/{name}/{version}/json").get("info") or {}
    expression = info.get("license_expression") or ""
    return expression, "PyPI" if expression else ""


# --- the decision ----------------------------------------------------------------------------------------------


def read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text("utf-8")) if path.is_file() else {}


def read_entries(path: Path, table: str, needs: str) -> list[dict]:
    """The [[table]] entries of a TOML file, each with the fields it needs."""
    entries = read_toml(path).get(table, [])
    if not isinstance(entries, list):
        raise Problem(f"{path.name}: write [[{table}]], not [{table}]")
    for entry in entries:
        missing = [
            f
            for f in ("ecosystem", "name", "license", needs)
            if not str(entry.get(f, "")).strip()
        ]
        if missing:
            raise Problem(
                f"{path.name}: {entry.get('name', 'an entry')} lacks {', '.join(missing)}"
            )
    return entries


def read_ours(path: Path) -> list[str]:
    data = read_toml(path)
    ours = data.get("ours", [])
    # Down to the owner: "https://github.com/" alone would skip everyone's code.
    if not isinstance(ours, list) or not all(
        re.fullmatch(r"https://[^/]+/[^/]+/(.*/)?", str(o)) for o in ours
    ):
        raise Problem(
            f'{path.name}: write ours as a list of addresses like "https://github.com/<owner>/"'
        )
    return ours


def matches(exception: dict, package: Package) -> bool:
    """Whether an exception's name, which may be a pattern such as "@img/sharp-libvips-*", covers a package."""
    return exception["ecosystem"] == package.ecosystem and fnmatch.fnmatchcase(
        package.name, exception["name"]
    )


def known_license(known: list[dict], package: Package) -> str:
    """The license an entry states for this version; the last one wins, so a repository's own beat the shared ones."""
    return next(
        (
            e["license"]
            for e in reversed(known)
            if (e["ecosystem"], e["name"]) == (package.ecosystem, package.name)
            and fnmatch.fnmatchcase(package.version, str(e.get("version", "*")))
        ),
        "",
    )


def check(
    packages: list[Package], known: list[dict], exceptions: list[dict], ask=look_up
) -> list[str]:
    """Fill in each package's license and what allows it; return one line for each package refused."""
    to_ask = [p for p in packages if p.ecosystem == "PyPI" and not p.source]
    with ThreadPoolExecutor(8) as pool:
        for package, (license, source) in zip(
            to_ask, pool.map(ask, to_ask), strict=True
        ):
            package.license, package.source = license, source
    refused = []
    for package in packages:
        stated = known_license(known, package)
        mine = [e for e in exceptions if matches(e, package)]
        exact = next((e for e in mine if e["name"] == package.name), None)
        if not package.license and stated and package.source != "not public":
            package.license, package.source = stated, "known license"
        elif (
            not package.license and exact and package.source == "not public"
        ):  # a pattern can't know what each package it covers says
            package.license, package.source = exact["license"], EXCEPTIONS
        exception = next((e for e in mine if e["license"] == package.license), None)
        where = f"{package.name} {package.version} ({package.lock})"
        if not package.license:
            refused.append(f"{where}: no license found")
        elif allowed(package.license):
            # An exception that had to say what the license is keeps its reason in the inventory.
            package.allowed_by = (
                exception["reason"] if package.source == EXCEPTIONS else "list"
            )
        elif exception:
            package.allowed_by = exception["reason"]
        elif mine:
            others = " or ".join(sorted({e["license"] for e in mine}))
            refused.append(
                f"{where}: is {package.license}, but its exception is for {others}"
            )
        else:
            refused.append(f"{where}: {package.license} is not an allowed license")
    return refused


def write_inventory(packages: list[Package], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as out:
        rows = csv.writer(out, lineterminator="\n")
        rows.writerow(
            [
                "ecosystem",
                "package",
                "version",
                "license",
                "allowed by",
                "license stated by",
                "lock file",
                "url",
            ]
        )
        for p in sorted(packages, key=lambda p: (p.lock, p.name.lower(), p.version)):
            rows.writerow(
                [
                    p.ecosystem,
                    p.name,
                    p.version,
                    p.license,
                    p.allowed_by or "REFUSED",
                    p.source,
                    p.lock,
                    p.url,
                ]
            )


def one_line(text: object) -> str:
    """A lock file is anyone's text: a line break in it could start a workflow command of its own."""
    return " ".join(str(text).split())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check every locked dependency's license."
    )
    parser.add_argument("root", type=Path, nargs="?", default=Path("."))
    parser.add_argument(
        "--inventory",
        type=Path,
        help="write every package and its license to this CSV file",
    )
    args = parser.parse_args(argv)
    try:
        own = args.root / EXCEPTIONS
        exceptions = read_entries(own, "package", "reason")
        known = read_entries(HERE / "known-licenses.toml", "package", "evidence")
        known += read_entries(own, "known", "evidence")
        packages, locks = read_locks(args.root, read_ours(own))
        refused = check(
            packages,
            known,
            exceptions,
        )
    except (Problem, OSError, ValueError) as problem:  # ValueError: not TOML or JSON
        print(f"::error title={TOOL}::{one_line(problem)}")
        return 2
    if args.inventory:
        write_inventory(packages, args.inventory)
    # Not one whose package was refused: that entry needs correcting, not removing.
    for entry in exceptions:
        covered = [p for p in packages if matches(entry, p)]
        needed = any(
            not p.allowed_by
            or (p.allowed_by != "list" and p.license == entry["license"])
            for p in covered
        )
        if not needed:
            name = f"{entry['name']} ({entry['ecosystem']}, {entry['license']})"
            print(
                f"::warning title={TOOL}::{EXCEPTIONS}: {one_line(name)} needs no exception now; remove it"
            )
    refused = [one_line(line) for line in refused]
    for line in refused:
        print(f"::error title={TOOL}::{line}")
    by_exception = sum(p.allowed_by not in ("", "list") for p in packages)
    counts = f"{len(packages)} packages in {locks} lock files"
    verdict = (
        f"{len(refused)} refused"
        if refused
        else f"all allowed, {by_exception} of them by an exception"
    )
    print(f"{counts}: {verdict}")
    if refused:
        print(
            f"Use another package, or, if a person agrees, add it to {EXCEPTIONS} with the reason"
            " (github.com/kilotronic/checks, dependency-license-check/README.md)."
        )
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(
                f"**Licenses:** {counts}: {verdict}\n\n"
                + "".join(f"- {line}\n" for line in refused)
            )
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
