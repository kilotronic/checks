# dependency-license-check

Lists every open-source package a repository's lock files install, with its license, and fails on a license that is
not on the allowed list. A buyer or a customer can ask for that list as proof of compliance.

It reads the lock files git tracks, packages used only for development and testing included:

| Lock file             | Packages                             | Where the license comes from             |
| --------------------- | ------------------------------------ | ---------------------------------------- |
| `uv.lock`             | Python                               | [deps.dev](https://deps.dev), then PyPI  |
| `package-lock.json`   | JavaScript                           | the lock file                            |
| `renv.lock`           | R                                    | the lock file                            |
| `.terraform.lock.hcl` | OpenTofu's and Terraform's providers | `[[known]]` in `license-exceptions.toml` |
| `Package.resolved`    | Swift                                | `[[known]]` in `license-exceptions.toml` |

The lock files of other package managers it knows of (`UNREAD` in
[`check.py`](src/dependency_license_check/check.py)) fail instead of being skipped. Only Python 3.11 or newer is needed; no
package is installed. The names and versions of public Python packages are sent to deps.dev and PyPI.

[vendored-license-check](../vendored-license-check/README.md) covers what no lock file names: third-party files
copied into the repository.

## Why this exists

`pip-licenses` and `license-checker` read the packages installed on one machine, so they miss what another platform
installs, and each needs its own allowed list in its own words ("MIT License", "BSD License"). This reads the lock
file, for every language at once, against one list of [SPDX](https://spdx.org/licenses/) licenses.

## What is allowed

Licenses that ask nothing beyond keeping their notice (MIT, Apache-2.0, BSD, ISC and the like) and MPL-2.0. The list
is `ALLOWED` in [`check.py`](src/dependency_license_check/check.py). GPL, AGPL and LGPL are not on it. A package whose
license can't be found is refused too.

## `license-exceptions.toml`

Optional, at the top of the checked repository:

```toml
# Your own organizations: packages installed from their repositories are not a third party's.
ours = ["https://github.com/example-org/"]

[[package]]
ecosystem = "PyPI" # or npm, CRAN, OpenTofu, SwiftPM
name = "psycopg" # or a pattern: "@img/sharp-libvips-*"
license = "LGPL-3.0-only"
reason = "Used unmodified, as a separately installed library"

# What a package's license is, when neither its lock file nor a public service says. The list still decides.
[[known]]
ecosystem = "OpenTofu"
name = "hashicorp/random"
license = "MPL-2.0"
evidence = "LICENSE in github.com/hashicorp/terraform-provider-random"
version = "3.*" # optional: only these versions
```

An exception is for that license only: if the package changes its license, the check fails again. One that nothing
needs any more is reported as a warning. `ours` comes before the first `[[package]]`.

## When it fails

- **"... is not an allowed license"**: use another package. If there is none, and a person agrees, add an exception
  with the reason.
- **"no license found"**: read the package's own license file and add it to the checked repository's `[[known]]`,
  saying where you read it. A PyPI, npm or CRAN package that many repositories meet can go in
  [`known-licenses.toml`](src/dependency_license_check/known-licenses.toml) here. For a package from a private
  registry, write an exception. A Python release a few hours old may not be listed yet: run the job again later.
- **"did not answer"**: deps.dev or PyPI was down. Run the job again.

## GitHub Action

After `actions/checkout`:

```yaml
- uses: kilotronic/checks/dependency-license-check@<commit of the release> # v1.3.1
```

Each run keeps the list as the file `open-source-licenses.csv` (artifact `open-source-licenses`) until GitHub deletes
it. The list of any commit can be made again from its lock files, so a run whose upload fails (GitHub's storage
allowance is used up, say) shows the error and still passes when the licenses do.

## pre-commit or prek hook

Runs when a lock file or `license-exceptions.toml` changes:

```yaml
- repo: https://github.com/kilotronic/checks
  rev: <commit of the release> # frozen: v1.3.1
  hooks:
    - id: dependency-license-check
```

## Command line

```bash
uvx --from "git+https://github.com/kilotronic/checks.git@v1.3.1#subdirectory=dependency-license-check" \
  dependency-license-check --inventory licenses.csv
```

It ends with 0 when every package is allowed, 1 when one is refused and 2 when it could not do its work.

## What it does not see

- Operating system packages in container images, and Python, Node.js and R themselves (R is GPL).
- GitHub Actions and the tools workflows download.
- Packages no lock file names: a `requirements.txt`, an R `DESCRIPTION`, `uv run --with`, `npx`.
- Libraries bundled inside a package, unless `known-licenses.toml` or the package's stated license includes them.
  numpy and scikit-learn, for example, bundle GCC's runtime libraries (GPL with an exception for this use, and
  LGPL), and pypdfium2 bundles PDFium; their stated licenses leave these out.

## Development

```bash
pip install -e ".[dev]"
ruff check . && pytest
```
