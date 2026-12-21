# Copyright (c) 2026 Kilotronic LLC.
# SPDX-License-Identifier: MIT
"""No network: the license service is a stand-in."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dependency_license_check.check as c

UV = """
version = 1
[[package]]
name = "our-service"
source = { editable = "." }
[[package]]
name = "our-client"
version = "0.1.0"
source = { git = "https://github.com/our-org/our-service?subdirectory=clients/python#abc" }
[[package]]
name = "psycopg"
version = "3.3.9"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
"""
NPM = json.dumps(
    {
        "packages": {
            "": {"name": "pages"},
            "node_modules/eslint": {"version": "10.15.0", "license": "MIT"},
            "node_modules/a/node_modules/@eslint/js": {
                "version": "10.0.1",
                "license": "MIT",
            },
        }
    }
)


def renv(**licenses: str) -> str:
    return json.dumps(
        {
            "Packages": {
                n: {"Package": n, "Version": "1.0", "License": text}
                for n, text in licenses.items()
            }
        }
    )


OURS = 'ours = ["https://github.com/our-org/"]\n'
LICENSES = {"psycopg": "LGPL-3.0-only", "httpx": "BSD-3-Clause"}


def ask(package: c.Package) -> tuple[str, str]:
    stated = LICENSES.get(package.name, "")
    return stated, "deps.dev" if stated else ""


class Expressions(unittest.TestCase):
    def test_allowed(self):
        for text in (
            "MIT",
            "Apache-2.0 OR GPL-3.0-only",
            "0BSD AND BSD-3-Clause AND CC0-1.0 AND MIT AND Zlib",
            "(GPL-2.0-only OR MIT) AND ISC",
            "Apache-2.0 WITH LLVM-exception",
        ):
            self.assertTrue(c.allowed(text), text)

    def test_refused(self):
        for text in (
            "LGPL-3.0-only",
            "MIT AND GPL-2.0-or-later",
            "MIT OR",
            "(MIT",
            "MIT)",
            "MIT ISC",
            "",
            "SEE LICENSE IN LICENSE.md",
            "GPL-3.0-only AND MIT OR AGPL-3.0-only",
        ):
            self.assertFalse(c.allowed(text), text)

    def test_r_licenses(self):
        for text, spdx in {
            "MIT + file LICENSE": "MIT",
            "MPL-2.0 | file LICENSE": "MPL-2.0",
            "GPL-2 | GPL-3": "GPL-2.0-only OR GPL-3.0-only",
            "Apache License (== 2.0) | file LICENSE": "Apache-2.0",
            "BSD_3_clause + file LICENSE": "BSD-3-Clause",
            "file LICENSE": "",
        }.items():
            self.assertEqual(c.from_r(text), spdx)


class Repository(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # GIT_* would point git at the repository a hook runs in.
        clean = mock.patch.dict("os.environ")
        clean.start()
        self.addCleanup(clean.stop)
        for name in [
            n
            for n in c.os.environ
            if n.startswith("GIT_") or n == "GITHUB_STEP_SUMMARY"
        ]:
            del c.os.environ[name]
        subprocess.run(["git", "init", "-q", folder.name], check=True)

    def add(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        subprocess.run(["git", "-C", str(self.root), "add", name], check=True)

    def run_check(self, *more: str) -> tuple[int, str]:
        out = io.StringIO()
        real = c.check
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(
                c,
                "check",
                lambda packages, known, exceptions: real(
                    packages, known, exceptions, ask
                ),
            ),
        ):
            return c.main([str(self.root), *more]), out.getvalue()

    def test_a_disallowed_license_is_refused_and_named(self):
        self.add("uv.lock", UV)
        self.add(c.EXCEPTIONS, OURS)
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(
            "psycopg 3.3.9 (uv.lock): LGPL-3.0-only is not an allowed license", out
        )
        self.assertIn(
            "2 packages in 1 lock files: 1 refused", out
        )  # our own two are not counted

    def test_an_exception_allows_it_and_the_inventory_gives_the_reason(self):
        self.add("uv.lock", UV)
        self.add("src/package-lock.json", NPM)
        self.add(c.EXCEPTIONS, OURS + exception("PyPI", "psycopg", "LGPL-3.0-only"))
        inventory = self.root / "out.csv"
        code, out = self.run_check("--inventory", str(inventory))
        self.assertEqual(code, 0, out)
        rows = {
            r["package"]: r for r in csv.DictReader(inventory.read_text().splitlines())
        }
        self.assertEqual(set(rows), {"psycopg", "httpx", "eslint", "@eslint/js"})
        self.assertEqual(rows["psycopg"]["allowed by"], "used as is")
        self.assertEqual(rows["httpx"]["allowed by"], "list")
        self.assertEqual(
            rows["@eslint/js"]["url"], "https://www.npmjs.com/package/@eslint/js"
        )

    def test_an_exception_stops_counting_when_the_license_changes(self):
        self.add("uv.lock", UV)
        self.add(c.EXCEPTIONS, exception("PyPI", "psycopg", "LGPL-2.1-only"))
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("is LGPL-3.0-only, but its exception is for LGPL-2.1-only", out)
        self.assertNotIn("remove it", out)

    def test_an_exception_nothing_needs_is_only_a_warning(self):
        self.add("package-lock.json", NPM)
        self.add(c.EXCEPTIONS, exception("npm", "gone", "GPL-3.0-only"))
        code, out = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn(
            "::warning title=dependency-license-check::license-exceptions.toml: gone",
            out,
        )

    def test_an_exception_needs_a_reason(self):
        self.add("package-lock.json", NPM)
        self.add(
            c.EXCEPTIONS,
            exception("npm", "x", "GPL-3.0-only").replace("used as is", " "),
        )
        code, out = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("x lacks reason", out)

    def test_r_packages_and_a_known_license(self):
        self.add(
            "renv.lock",
            renv(
                cli="MIT + file LICENSE",
                diffobj="GPL-2 | GPL-3",
                stringi="file LICENSE",
            ),
        )
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(
            "diffobj 1.0 (renv.lock): GPL-2.0-only OR GPL-3.0-only is not", out
        )
        self.assertIn(
            "stringi 1.0 (renv.lock): BSD-3-Clause AND GPL-2.0-or-later AND ICU is not",
            out,
        )
        self.assertIn("2 refused", out)

    def test_a_package_with_no_license_is_refused(self):
        self.add(
            "package-lock.json",
            json.dumps({"packages": {"node_modules/x": {"version": "1.0.0"}}}),
        )
        self.assertIn(
            "x 1.0.0 (package-lock.json): no license found", self.run_check()[1]
        )

    def test_a_python_package_from_elsewhere_is_never_looked_up_by_name(self):
        self.add(
            "uv.lock",
            UV.replace(
                "https://pypi.org/simple", "https://packages.example.com/simple"
            ),
        )
        self.assertIn("httpx 0.28.1 (uv.lock): no license found", self.run_check()[1])

    def test_an_exception_may_state_the_license_of_a_package_from_elsewhere(self):
        self.add(
            "uv.lock",
            UV.replace(
                "https://pypi.org/simple", "https://packages.example.com/simple"
            ),
        )
        self.add(
            c.EXCEPTIONS,
            OURS
            + exception("PyPI", "httpx", "MIT")
            + exception("PyPI", "psycopg", "LGPL-3.0-only"),
        )
        inventory = self.root / "out.csv"
        code, out = self.run_check("--inventory", str(inventory))
        self.assertEqual(code, 0, out)
        self.assertNotIn("remove it", out)
        rows = {
            r["package"]: r for r in csv.DictReader(inventory.read_text().splitlines())
        }
        self.assertEqual(rows["httpx"]["allowed by"], "used as is")

    def test_a_known_license_is_not_given_to_a_package_from_elsewhere(self):
        lock = UV.replace(
            "https://pypi.org/simple", "https://packages.example.com/simple"
        )
        self.add("uv.lock", lock.replace('"httpx"', '"jinja2"'))
        self.assertIn("jinja2 0.28.1 (uv.lock): no license found", self.run_check()[1])

    def test_opentofu_providers(self):
        provider = 'provider "registry.opentofu.org/%s" {\n  version     = "1.2.3"\n  hashes = []\n}\n'
        self.add(
            "infra/.terraform.lock.hcl",
            provider % "hashicorp/azurerm" + "\n" + provider % "someone/new",
        )
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(
            "someone/new 1.2.3 (infra/.terraform.lock.hcl): no license found", out
        )
        self.assertIn("2 packages in 1 lock files: 1 refused", out)

    def test_swift_packages(self):
        pin = {
            "kind": "remoteSourceControl",
            "state": {"revision": "abc", "version": "2.0.1"},
        }
        known, unknown = (
            "https://github.com/ionic-team/ion-ios-filesystem.git",
            "https://github.com/someone/new",
        )
        self.add(
            "ios/Package.resolved",
            json.dumps({"pins": [pin | {"location": u} for u in (known, unknown)]}),
        )
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("someone/new 2.0.1 (ios/Package.resolved): no license found", out)
        self.assertIn("2 packages in 1 lock files: 1 refused", out)

    def test_an_exception_may_cover_a_family_of_packages(self):
        family = {
            "@img/lib-linux": "LGPL-3.0-or-later",
            "@img/lib-mac": "LGPL-3.0-or-later",
            "@img/lib-new": "GPL-3.0-only",
        }
        lock = {
            f"node_modules/{n}": {"version": "1.0.0", "license": text}
            for n, text in family.items()
        }
        self.add("package-lock.json", json.dumps({"packages": lock}))
        self.add(c.EXCEPTIONS, exception("npm", "@img/lib-*", "LGPL-3.0-or-later"))
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("1 refused", out)
        self.assertIn(
            "lib-new 1.0.0 (package-lock.json): is GPL-3.0-only, but its exception is for LGPL-3.0",
            out,
        )
        self.assertNotIn("remove it", out)

    def test_a_pattern_never_states_a_missing_license(self):
        self.add(
            "package-lock.json",
            json.dumps({"packages": {"node_modules/x-new": {"version": "1.0.0"}}}),
        )
        self.add(c.EXCEPTIONS, exception("npm", "x-*", "MIT"))
        self.assertIn(
            "x-new 1.0.0 (package-lock.json): no license found", self.run_check()[1]
        )

    def test_one_package_may_need_two_exceptions(self):
        # Two versions in one repository, under two licenses.
        lock = {"node_modules/x": {"version": "1.0.0", "license": "GPL-2.0-only"}}
        lock["node_modules/y/node_modules/x"] = {
            "version": "2.0.0",
            "license": "GPL-3.0-only",
        }
        self.add("package-lock.json", json.dumps({"packages": lock}))
        self.add(
            c.EXCEPTIONS,
            exception("npm", "x", "GPL-2.0-only")
            + exception("npm", "x", "GPL-3.0-only"),
        )
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertNotIn("remove it", out)

    def test_our_own_code_is_named_down_to_the_owner(self):
        self.add("uv.lock", UV)
        for wrong in (
            'ours = ["https://github.com/"]\n',
            'ours = "https://github.com/our-org/"\n',
        ):
            self.add(c.EXCEPTIONS, wrong)
            code, out = self.run_check()
            self.assertEqual(code, 2)
            self.assertIn("write ours as a list", out)

    def test_what_it_cannot_read_fails(self):
        self.assertEqual(self.run_check()[0], 2)  # no lock file at all
        self.add("package-lock.json", json.dumps({"packages": {"": {}}}))
        self.assertIn("no packages found in it", self.run_check()[1])
        self.add("package-lock.json", NPM)
        self.add("ui/yarn.lock", "")
        code, out = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("ui/yarn.lock", out)


class Ours(unittest.TestCase):
    def test_every_way_a_lock_file_writes_a_git_address(self):
        ours = ["https://github.com/our-org/"]
        for location in (
            "https://github.com/our-org/x?rev=1#abc",
            "git+https://github.com/our-org/x.git#abc",
            "git+ssh://git@github.com/our-org/x.git#abc",
            "ssh://git@github.com/our-org/x",
            "git@github.com:our-org/x.git",
        ):
            self.assertTrue(c.is_ours(location, ours), location)
        for location in (
            "",
            "https://github.com/our-org-2/x",
            "https://registry.npmjs.org/x/-/x-1.0.0.tgz",
        ):
            self.assertFalse(c.is_ours(location, ours), location)


class LookUp(unittest.TestCase):
    package = c.Package("PyPI", "x", "1.0", "uv.lock")

    def answer(self, *answers: dict) -> tuple[str, str]:
        with mock.patch.object(c, "fetch", side_effect=answers):
            return c.look_up(self.package)

    def test_deps_dev_then_pypi(self):
        self.assertEqual(self.answer({"licenses": ["MIT"]}), ("MIT", "deps.dev"))
        self.assertEqual(
            self.answer({"licenses": ["MIT", "ISC OR GPL-3.0-only"]}),
            ("MIT AND (ISC OR GPL-3.0-only)", "deps.dev"),
        )
        self.assertEqual(
            self.answer({}, {"info": {"license_expression": "MIT"}}), ("MIT", "PyPI")
        )
        self.assertEqual(
            self.answer(
                {"licenses": ["non-standard"]}, {"info": {"license_expression": None}}
            ),
            ("", ""),
        )

    def test_an_unreachable_service_fails_the_run_rather_than_the_package(self):
        with (
            mock.patch.object(
                c.urllib.request, "urlopen", side_effect=OSError("down")
            ) as asked,
            mock.patch.object(c.time, "sleep"),
            self.assertRaisesRegex(c.Problem, "api.deps.dev did not answer"),
        ):
            c.look_up(self.package)
        self.assertEqual(asked.call_count, 4)


def exception(ecosystem: str, name: str, license: str) -> str:
    return f'[[package]]\necosystem = "{ecosystem}"\nname = "{name}"\nlicense = "{license}"\nreason = "used as is"\n'


if __name__ == "__main__":
    unittest.main()
