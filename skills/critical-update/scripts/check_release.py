#!/usr/bin/env python3
"""Check whether a release of a package or image is published.

Usage:
  check_release.py <ecosystem> <package> <version>     # is this version published?
  check_release.py <ecosystem> <package> --latest [P]  # latest stable version, optionally with prefix P

Output: "available|missing|latest <ecosystem> <package> <version> [<date>]", where <date> is the
release's publish date (YYYY-MM-DD) when the registry gives one. On Docker Hub it is the tag's last push.

Ecosystems:
  packagist  laravel/framework, symfony/http-kernel    (Composer)
  npm        next, @angular/core
  pypi       django
  docker     php, library/php, bitnami/redis            (Docker Hub; version = full tag, e.g. 8.5.23-fpm-alpine)
  github     owner/repo                                 (release or tag; a leading "v" is ignored)

Exit status: 0 published (or latest found), 1 not published (or nothing matches), 2 error.
Stdlib only; reads GITHUB_TOKEN from the environment for the github ecosystem when set.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

HTTP_TIMEOUT = 20
USER_AGENT = "check-release/1.0"
STABLE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


class CheckError(Exception):
    pass


def get_json(url: str, headers: dict[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise CheckError(f"HTTP {exc.code} from {urllib.parse.urlsplit(url).netloc}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise CheckError(f"network error: {getattr(exc, 'reason', exc)}") from exc


def norm(version: str) -> str:
    return version[1:] if version[:1] in "vV" and version[1:2].isdigit() else version


def key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in norm(version).split("."))


def day(timestamp: object) -> str | None:
    return timestamp[:10] if isinstance(timestamp, str) and len(timestamp) >= 10 else None


def versions(ecosystem: str, package: str) -> dict[str, str | None]:
    """All published version strings of a package, each with its publish date (YYYY-MM-DD) or None."""
    if ecosystem == "packagist":
        data = get_json(f"https://repo.packagist.org/p2/{package}.json")
        if not data:
            raise CheckError(f"package not found: {package}")
        return {v["version"]: day(v.get("time")) for v in data["packages"].get(package, [])}
    if ecosystem == "npm":
        data = get_json(f"https://registry.npmjs.org/{urllib.parse.quote(package, safe='@')}")
        if not data:
            raise CheckError(f"package not found: {package}")
        times = data.get("time", {})
        return {v: day(times.get(v)) for v in data.get("versions", {})}
    if ecosystem == "pypi":
        data = get_json(f"https://pypi.org/pypi/{package}/json")
        if not data:
            raise CheckError(f"package not found: {package}")
        return {
            v: min((day(f.get("upload_time_iso_8601")) or "" for f in files), default="") or None
            for v, files in data.get("releases", {}).items()
        }
    if ecosystem == "github":
        headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"} if os.environ.get("GITHUB_TOKEN") else {}
        found: dict[str, str | None] = {}
        for kind in ("releases", "tags"):
            data = get_json(f"https://api.github.com/repos/{package}/{kind}?per_page=100", headers)
            if data is None:
                raise CheckError(f"repository not found: {package}")
            for item in data:
                name = item.get("tag_name") or item.get("name")
                if name and not item.get("draft"):
                    found.setdefault(norm(name), day(item.get("published_at")))
        return found
    raise CheckError(f"unknown ecosystem: {ecosystem}")


def docker_repo(package: str) -> str:
    return package if "/" in package else f"library/{package}"


def docker_tag(package: str, tag: str) -> tuple[bool, str | None]:
    data = get_json(f"https://hub.docker.com/v2/repositories/{docker_repo(package)}/tags/{urllib.parse.quote(tag)}")
    return data is not None, day((data or {}).get("last_updated"))


def docker_tags(package: str, prefix: str) -> dict[str, str | None]:
    url = f"https://hub.docker.com/v2/repositories/{docker_repo(package)}/tags?page_size=100"
    if prefix:
        url += f"&name={urllib.parse.quote(prefix)}"
    tags: dict[str, str | None] = {}
    for _ in range(10):  # 1000 tags is plenty for one prefix
        data = get_json(url)
        if not data:
            break
        tags.update({t["name"]: day(t.get("last_updated")) for t in data.get("results", [])})
        url = data.get("next")
        if not url:
            break
    return tags


def latest(ecosystem: str, package: str, prefix: str) -> tuple[str, str | None] | None:
    found = docker_tags(package, prefix) if ecosystem == "docker" else versions(ecosystem, package)
    stable = {norm(v): d for v, d in found.items() if STABLE.match(v)}
    if prefix:
        stable = {v: d for v, d in stable.items() if v == prefix or v.startswith(prefix.rstrip(".") + ".")}
    if not stable:
        return None
    best = max(stable, key=key)
    return best, stable[best]


def line(*fields: str | None) -> str:
    return " ".join(f for f in fields if f)


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    ecosystem, package, arg = argv[0], argv[1], argv[2]
    try:
        if arg == "--latest":
            prefix = argv[3] if len(argv) > 3 else ""
            found = latest(ecosystem, package, prefix)
            if found is None:
                print(f"none {ecosystem} {package} {prefix or '(any)'}")
                return 1
            print(line("latest", ecosystem, package, *found))
            return 0
        if ecosystem == "docker":
            ok, date = docker_tag(package, arg)
        else:
            dates = {norm(v): d for v, d in versions(ecosystem, package).items()}
            ok, date = norm(arg) in dates, dates.get(norm(arg))
    except CheckError as exc:
        print(f"error {ecosystem} {package}: {exc}")
        return 2
    print(line("available" if ok else "missing", ecosystem, package, arg, date))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
