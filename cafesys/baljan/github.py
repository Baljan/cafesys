"""Stores the files of uploaded blipp themes in a GitHub repo with Pages.

Heroku forgets files on disk, and the blipp is already served from Pages. The
theme repo holds nothing but files, so that the token cannot reach any code.
"""

import base64

import requests
from django.conf import settings

TIMEOUT = 20
COMMIT_ATTEMPTS = 3


class GithubError(Exception):
    pass


def is_configured():
    return bool(settings.BLIPP_THEMES_REPO and settings.BLIPP_THEMES_TOKEN)


def file_url(name):
    return f"{settings.BLIPP_THEMES_URL.rstrip('/')}/{name}"


def _call(method, path, data=None):
    url = f"{settings.BLIPP_THEMES_API}/repos/{settings.BLIPP_THEMES_REPO}/git/{path}"
    try:
        resp = requests.request(
            method,
            url,
            json=data,
            timeout=TIMEOUT,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {settings.BLIPP_THEMES_TOKEN}",
            },
        )
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as e:
        raise GithubError(f"{method} {path}: {e}") from e


def create_blob(content):
    """Upload a file without making it part of the repo yet. Returns its sha."""
    data = {"content": base64.b64encode(content).decode(), "encoding": "base64"}
    return _call("POST", "blobs", data)["sha"]


def commit(message, files):
    """Commit {name: blob sha, or None to delete} on top of main."""
    tree = [
        {"path": name, "mode": "100644", "type": "blob", "sha": sha}
        for name, sha in files.items()
    ]
    for attempt in range(1, COMMIT_ATTEMPTS + 1):
        parent = _call("GET", "ref/heads/main")["object"]["sha"]
        base_tree = _call("GET", f"commits/{parent}")["tree"]["sha"]
        new_tree = _call("POST", "trees", {"base_tree": base_tree, "tree": tree})
        new = _call(
            "POST",
            "commits",
            {"message": message, "tree": new_tree["sha"], "parents": [parent]},
        )
        try:
            _call("PATCH", "refs/heads/main", {"sha": new["sha"]})
            return
        except GithubError:
            # Somebody else got there first, try again on top of that.
            if attempt == COMMIT_ATTEMPTS:
                raise


def is_live(name, cache_buster):
    """Whether Pages serves the file. A new query each time avoids cached 404s."""
    try:
        resp = requests.head(
            file_url(name), params={"check": cache_buster}, timeout=TIMEOUT
        )
    except requests.RequestException:
        return False
    return resp.status_code == 200
