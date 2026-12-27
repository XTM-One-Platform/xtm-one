# SPDX-License-Identifier: Apache-2.0

"""How a GitHub repository is named: ``owner/repo``, or any URL of it."""

_GITHUB_URL_PREFIXES = (
    "https://github.com/",
    "http://github.com/",
    "github.com/",
)


def normalize_github_repo(repo: str) -> str:
    """Extract ``owner/repo`` from a full GitHub URL or return as-is.

    Handles formats like:

    - ``https://github.com/owner/repo``
    - ``https://github.com/owner/repo.git``
    - ``http://github.com/owner/repo/tree/main/subdir``
    - ``github.com/owner/repo``
    - ``owner/repo``  (already correct)

    Uses string operations instead of regex to avoid ReDoS.

    >>> normalize_github_repo("https://github.com/acme/widgets.git")
    'acme/widgets'
    >>> normalize_github_repo("owner/repo")
    'owner/repo'
    """
    repo = repo.strip().rstrip("/")
    lower = repo.lower()
    for prefix in _GITHUB_URL_PREFIXES:
        if lower.startswith(prefix):
            repo = repo[len(prefix) :]
            break
    else:
        return repo
    if repo.endswith(".git"):
        repo = repo[:-4]
    parts = repo.split("/")
    if len(parts) >= 2 and parts[0] and parts[1]:
        return f"{parts[0]}/{parts[1]}"
    return repo
