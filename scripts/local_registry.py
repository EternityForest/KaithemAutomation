# SPDX-License-Identifier: GPL-3.0-or-later
"""List images in the local registry (localhost:5000) and optionally
delete one by digest.

Uses the registry's HTTP API v2 (stdlib only):
  GET    /v2/_catalog                  repository list (Link-paginated)
  GET    /v2/<repo>/tags/list          tags of one repository
  HEAD   /v2/<repo>/manifests/<ref>    resolve a tag to its digest
  DELETE /v2/<repo>/manifests/<digest> delete that manifest

DELETE requires the registry to run with
REGISTRY_STORAGE_DELETE_ENABLED=true (see the `registry` fixture in
tests.toml, which sets it). Deleting removes the manifest/tag only:
the underlying blobs stay untagged and still use disk until the
registry garbage-collects them (`registry garbage-collect`), so a
delete does not immediately reclaim the image's space.

Modes:
  --list    print a numbered repo:tag list and exit
  (default) interactive: list, prompt for a number or exact
            repo:tag, confirm, delete, repeat until `q`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def _request(
    url: str, method: str = "GET", accept: str | None = None
) -> tuple[int, dict[str, str], bytes]:
    """One HTTP request; returns (status, headers, body) without raising
    on HTTP error statuses (callers branch on the code)."""
    request = urllib.request.Request(url, method=method)
    if accept:
        request.add_header("Accept", accept)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers or {}), error.read()


def _catalog(base: str) -> list[str]:
    """All repositories, following Link pagination."""
    repos: list[str] = []
    url: str | None = f"{base}/v2/_catalog?n=100"
    while url:
        status, headers, body = _request(url)
        if status != 200:
            raise SystemExit(
                f"GET {url} failed ({status}): {body[:200]!r} "
                "(is the registry fixture up?)"
            )
        payload = json.loads(body)
        repos.extend(payload.get("repositories") or [])
        link = headers.get("Link", "")
        match = NEXT_LINK_RE.search(link)
        url = urllib.parse.urljoin(base, match.group(1)) if match else None
    return repos


def _tags(base: str, repo: str) -> list[str]:
    """All tags of one repository; a repo with no tags 404s -> []."""
    quoted = urllib.parse.quote(repo, safe="/")
    status, _headers, body = _request(f"{base}/v2/{quoted}/tags/list?n=100")
    if status == 404:
        return []
    if status != 200:
        raise SystemExit(
            f"GET tags/list for {repo} failed ({status}): {body[:200]!r}"
        )
    return json.loads(body).get("tags") or []


def list_entries(base: str) -> list[tuple[str, str]]:
    """Every (repo, tag) currently in the registry, sorted."""
    entries: list[tuple[str, str]] = []
    for repo in _catalog(base):
        entries.extend((repo, tag) for tag in _tags(base, repo))
    return sorted(entries)


def show(entries: list[tuple[str, str]]) -> None:
    if not entries:
        print("Registry is empty: no images.")
        return
    for index, (repo, tag) in enumerate(entries, start=1):
        print(f"{index:>3}  {repo}:{tag}")


def _parse_choice(
    text: str, entries: list[tuple[str, str]]
) -> tuple[str, str] | None:
    """Resolve prompt input (number, or exact repo:tag) to an entry."""
    text = text.strip()
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(entries):
            return entries[index - 1]
        print(f"No image #{index}.")
        return None
    if ":" in text:
        repo, _, tag = text.rpartition(":")
        if (repo, tag) in entries:
            return (repo, tag)
    print(f"Not found: {text!r} (enter a number or exact repo:tag).")
    return None


def delete_tag(base: str, repo: str, tag: str) -> bool:
    """DELETE the manifest `tag` points at; True on success (202)."""
    quoted_repo = urllib.parse.quote(repo, safe="/")
    quoted_tag = urllib.parse.quote(tag, safe="")
    status, headers, body = _request(
        f"{base}/v2/{quoted_repo}/manifests/{quoted_tag}",
        method="HEAD",
        accept=MANIFEST_ACCEPT,
    )
    if status != 200:
        print(f"HEAD {repo}:{tag} failed ({status}): {body[:200]!r}")
        return False
    digest = headers.get("Docker-Content-Digest", "")
    if not digest:
        print(f"No Docker-Content-Digest for {repo}:{tag}; cannot delete.")
        return False
    status, _headers, body = _request(
        f"{base}/v2/{quoted_repo}/manifests/{digest}", method="DELETE"
    )
    if status == 202:
        print(f"Deleted {repo}:{tag} ({digest}).")
        print(
            "Note: blobs are untagged, not freed, until the registry "
            "garbage-collects (docker exec local-registry registry "
            "garbage-collect /var/lib/registry/config.yml). Push the "
            "image again to restore the tag if it is still local."
        )
        return True
    hint = (
        " (is REGISTRY_STORAGE_DELETE_ENABLED=true?)"
        if status in (405, 400)
        else ""
    )
    print(f"DELETE {repo}@{digest} failed ({status}){hint}: {body[:200]!r}")
    return False


def interactive(base: str) -> int:
    while True:
        entries = list_entries(base)
        show(entries)
        if not entries:
            return 0
        try:
            choice = input(
                "\nDelete which image? Number or repo:tag "
                "('q' or empty to quit): "
            )
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not choice.strip() or choice.strip().lower() in ("q", "quit"):
            return 0
        entry = _parse_choice(choice, entries)
        if entry is None:
            continue
        repo, tag = entry
        try:
            answer = input(f"Delete {repo}:{tag}? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            continue
        delete_tag(base, repo, tag)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        default=os.environ.get(
            "LOCAL_REGISTRY", "http://localhost:5000"
        ).rstrip("/"),
        help="registry base URL (default $LOCAL_REGISTRY or "
        "http://localhost:5000)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="just list repo:tag entries and exit",
    )
    args = parser.parse_args(argv)
    if args.list:
        show(list_entries(args.base))
        return 0
    return interactive(args.base)


if __name__ == "__main__":
    sys.exit(main())
