"""Shared, stdlib-only reader and verifier for deploy/pins.json.

Used by deploy/build-image.sh, deploy/create-site.sh, deploy/compose/Containerfile.ai-call-center
(inside the image build) and the WF-02 CI test-site setup, so every consumer fetches and checks
upstream code the same way:

* ``fetch DEST``: ``git init`` + ``git fetch --depth 1 <url> <commit_sha>`` + detached checkout,
  then assert ``git rev-parse HEAD`` equals the recorded SHA and the tree is clean, BEFORE any
  of that code is installed or executed. Tags are labels only and are never used to fetch.
* ``verify-apps APPS_DIR``: assert each ``APPS_DIR/<name>`` HEAD equals its recorded SHA
  (run after Bench has cloned the verified checkouts and before ``.git`` is removed).
* ``verify-frappe-docker DIR``: HEAD equals the pinned frappe_docker SHA and
  ``git status --porcelain --ignored --untracked-files=all`` is empty.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PINS_PATH = Path(__file__).resolve().parent.parent / "pins.json"
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"[^\s@]+:[^\s@]+@sha256:[0-9a-f]{64}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
FETCH_WAITS_SECONDS: tuple[int, ...] = (5, 15, 45)
FETCH_ATTEMPTS = len(FETCH_WAITS_SECONDS) + 1


class PinError(Exception):
    """Raised when pins.json is malformed or a checkout does not match its pin."""


def load(path: Path = PINS_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    validate(data)
    return data  # type: ignore[no-any-return]


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise PinError(message)


def validate(data: Any) -> None:
    _require(isinstance(data, dict) and data.get("schema") == 1, "pins.json: schema must be 1")
    sources = data.get("sources")
    _require(isinstance(sources, list) and len(sources) > 0, "pins.json: sources must be non-empty")
    names: set[str] = set()
    for src in sources:
        _require(isinstance(src, dict), "pins.json: each source must be an object")
        name = src.get("name", "")
        _require(isinstance(name, str) and bool(NAME_RE.fullmatch(name)), f"bad name {name!r}")
        _require(name not in names, f"pins.json: duplicate source {name}")
        names.add(name)
        url = src.get("url", "")
        _require(
            isinstance(url, str) and url.startswith("https://github.com/"),
            f"{name}: url must be https://github.com/...",
        )
        sha = src.get("commit_sha", "")
        _require(
            isinstance(sha, str) and bool(SHA_RE.fullmatch(sha)),
            f"{name}: commit_sha must be 40 lowercase hex",
        )
        version = src.get("version", "")
        _require(
            isinstance(version, str) and bool(VERSION_RE.fullmatch(version)),
            f"{name}: version must be X.Y.Z",
        )
        for key in ("ref", "license"):
            _require(isinstance(src.get(key), str) and src[key] != "", f"{name}: {key} required")
    _require(sources[0]["name"] == "frappe", "pins.json: first source must be frappe")

    bench = data.get("bench")
    _require(isinstance(bench, dict), "pins.json: bench required")
    _require(
        bool(VERSION_RE.fullmatch(str(bench.get("version", "")))),
        "pins.json: bench.version must be X.Y.Z",
    )
    _require(isinstance(bench.get("requirements"), str), "pins.json: bench.requirements required")

    fd = data.get("frappe_docker")
    _require(isinstance(fd, dict), "pins.json: frappe_docker required")
    _require(
        bool(SHA_RE.fullmatch(str(fd.get("commit_sha", "")))),
        "frappe_docker: commit_sha must be 40 lowercase hex",
    )

    image = data.get("image")
    _require(isinstance(image, dict), "pins.json: image required")
    for key in ("dockerfile_frontend", "python_base"):
        _require(
            bool(DIGEST_RE.fullmatch(str(image.get(key, "")))),
            f"image.{key} must be name:tag@sha256:<64 hex>",
        )
    for key in (
        "node_sha256_linux_x64",
        "node_sha256_linux_arm64",
        "wkhtmltopdf_sha256_amd64",
        "wkhtmltopdf_sha256_arm64",
    ):
        _require(bool(HEX64_RE.fullmatch(str(image.get(key, "")))), f"image.{key} must be 64 hex")
    _require(
        bool(SHA_RE.fullmatch(str(image.get("nltk_data_commit", "")))),
        "image.nltk_data_commit must be 40 lowercase hex",
    )
    for key in (
        "nltk_data_sha256_averaged_perceptron_tagger_eng",
        "nltk_data_sha256_punkt_tab",
        "nltk_data_sha256_brown",
    ):
        _require(bool(HEX64_RE.fullmatch(str(image.get(key, "")))), f"image.{key} must be 64 hex")
    for key in ("node_version", "yarn_version"):
        _require(bool(VERSION_RE.fullmatch(str(image.get(key, "")))), f"image.{key} must be X.Y.Z")
    for key in ("yarn_sha512_base64", "wkhtmltopdf_version", "wkhtmltopdf_distro", "tag"):
        _require(isinstance(image.get(key), str) and image[key] != "", f"image.{key} required")

    receptionist = data.get("receptionist")
    _require(isinstance(receptionist, dict), "pins.json: receptionist required")
    _require(
        bool(VERSION_RE.fullmatch(str(receptionist.get("uv_version", "")))),
        "receptionist.uv_version must be X.Y.Z",
    )
    for key in ("uv_sha256_linux_x64", "uv_sha256_linux_arm64"):
        _require(
            bool(HEX64_RE.fullmatch(str(receptionist.get(key, "")))),
            f"receptionist.{key} must be 64 hex",
        )
    _require(
        isinstance(receptionist.get("tag"), str) and receptionist["tag"] != "",
        "receptionist.tag required",
    )


def check_containerfile(data: dict[str, Any], containerfile: Path) -> None:
    """The `# syntax=` frontend cannot come from a build arg, so pin it here against pins.json."""
    first = containerfile.read_text(encoding="utf-8").splitlines()[0]
    expected = f"# syntax={data['image']['dockerfile_frontend']}"
    _require(first == expected, f"{containerfile}: first line must be {expected!r}, got {first!r}")


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def head_sha(repo: Path) -> str:
    return _git("-C", str(repo), "rev-parse", "HEAD")


def assert_head(repo: Path, expected: str, label: str) -> None:
    actual = head_sha(repo)
    _require(actual == expected, f"{label}: HEAD {actual} != pinned {expected}")
    print(f"verified {label} HEAD == {expected}")


def assert_clean(repo: Path, label: str, *, include_ignored: bool) -> None:
    args = ["-C", str(repo), "status", "--porcelain", "--untracked-files=all"]
    if include_ignored:
        args.append("--ignored")
    status = _git(*args)
    _require(status == "", f"{label}: working tree is not clean:\n{status}")


def select(data: dict[str, Any], only: list[str] | None) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = data["sources"]
    if not only:
        return sources
    known = {s["name"] for s in sources}
    unknown = sorted(set(only) - known)
    _require(not unknown, f"unknown source(s): {', '.join(unknown)}")
    return [s for s in sources if s["name"] in only]


def _fetch_with_retry(name: str, repo: Path, url: str, sha: str) -> None:
    """Retry only the network fetch, so a transient GitHub refusal does not fail the whole run."""
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            _git("-C", str(repo), "fetch", "-q", "--depth", "1", "--no-tags", url, sha)
            return
        except subprocess.CalledProcessError as exc:
            if attempt == FETCH_ATTEMPTS:
                raise
            wait = FETCH_WAITS_SECONDS[attempt - 1]
            print(
                f"{name}: fetch attempt {attempt} of {FETCH_ATTEMPTS} failed "
                f"(exit {exc.returncode}); next wait {wait} s",
                file=sys.stderr,
            )
            time.sleep(wait)


def fetch(data: dict[str, Any], dest: Path, only: list[str] | None = None) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for src in select(data, only):
        repo = dest / src["name"]
        _require(not repo.exists(), f"{repo} already exists; refusing to reuse an unverified tree")
        _git("init", "-q", str(repo))
        _fetch_with_retry(src["name"], repo, src["url"], src["commit_sha"])
        _git(
            "-C",
            str(repo),
            "-c",
            "advice.detachedHead=false",
            "checkout",
            "-q",
            "--detach",
            "FETCH_HEAD",
        )
        assert_head(repo, src["commit_sha"], f"{src['name']} ({src['ref']}) fetched")
        assert_clean(repo, src["name"], include_ignored=True)


def verify_apps(data: dict[str, Any], apps_dir: Path, only: list[str] | None = None) -> None:
    for src in select(data, only):
        assert_head(apps_dir / src["name"], src["commit_sha"], str(apps_dir / src["name"]))


def verify_frappe_docker(data: dict[str, Any], repo: Path) -> None:
    assert_head(repo, data["frappe_docker"]["commit_sha"], f"frappe_docker {repo}")
    assert_clean(repo, f"frappe_docker {repo}", include_ignored=True)


def get_value(data: dict[str, Any], dotted: str) -> str:
    node: Any = data
    for part in dotted.split("."):
        if isinstance(node, list):
            matches = [item for item in node if isinstance(item, dict) and item.get("name") == part]
            _require(len(matches) == 1, f"no unique list entry named {part!r}")
            node = matches[0]
        else:
            _require(isinstance(node, dict) and part in node, f"missing key {dotted!r}")
            node = node[part]
    _require(isinstance(node, str), f"{dotted!r} is not a scalar string")
    return str(node)


def expected_versions(data: dict[str, Any]) -> dict[str, str]:
    return {s["name"]: s["version"] for s in data["sources"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read and verify deploy/pins.json")
    parser.add_argument("--pins", type=Path, default=PINS_PATH)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--containerfile", type=Path)
    p_get = sub.add_parser("get")
    p_get.add_argument("key")
    sub.add_parser("sources")
    sub.add_parser("versions")
    p_fetch = sub.add_parser("fetch")
    p_fetch.add_argument("dest", type=Path)
    p_fetch.add_argument("--only", nargs="+")
    p_apps = sub.add_parser("verify-apps")
    p_apps.add_argument("apps_dir", type=Path)
    p_apps.add_argument("--only", nargs="+")
    p_fd = sub.add_parser("verify-frappe-docker")
    p_fd.add_argument("repo", type=Path)
    args = parser.parse_args(argv)

    try:
        data = load(args.pins)
        if args.cmd == "validate":
            if args.containerfile:
                check_containerfile(data, args.containerfile)
            print(f"{args.pins}: valid ({len(data['sources'])} sources)")
        elif args.cmd == "get":
            print(get_value(data, args.key))
        elif args.cmd == "sources":
            for src in data["sources"]:
                print("\t".join((src["name"], src["url"], src["ref"], src["commit_sha"])))
        elif args.cmd == "versions":
            print(json.dumps(expected_versions(data), sort_keys=True))
        elif args.cmd == "fetch":
            fetch(data, args.dest, args.only)
        elif args.cmd == "verify-apps":
            verify_apps(data, args.apps_dir, args.only)
        elif args.cmd == "verify-frappe-docker":
            verify_frappe_docker(data, args.repo)
    except (PinError, subprocess.CalledProcessError, OSError, json.JSONDecodeError) as exc:
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else ""
        print(f"Error: {exc} {detail}".rstrip(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
