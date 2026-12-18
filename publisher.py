"""GitHub Pages publisher for Gulf Coast Deals public index.html.

Reads GITHUB_PAGES_URL and GITHUB_PAGES_REPO_DIR from .env, copies the public
index.html into <GITHUB_PAGES_REPO_DIR>/docs/index.html, commits & pushes only
when the file actually changed, and degrades gracefully if offline.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from dashboard import DEFAULT_LOCAL_DASHBOARD
from notifier import _resolve_env_map

logger = logging.getLogger("gulf_coast_deals.publisher")


def resolve_github_pages_config(config: Dict[str, Any]) -> Dict[str, Optional[str]]:
    file_env = _resolve_env_map(config)
    url = (os.environ.get("GITHUB_PAGES_URL") or file_env.get("GITHUB_PAGES_URL") or "").strip() or None
    repo_dir = (
        os.environ.get("GITHUB_PAGES_REPO_DIR") or file_env.get("GITHUB_PAGES_REPO_DIR") or ""
    ).strip() or None
    return {"url": url, "repo_dir": repo_dir}


def _run_git(args: list[str], cwd: Path, timeout: int = 25) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _has_unpushed_commits(repo_dir: Path) -> bool:
    """Return True if HEAD exists and has commits not yet pushed to upstream."""
    head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=repo_dir, timeout=5)
    if head.returncode != 0:
        return False
    ahead = _run_git(["rev-list", "--count", "@{u}..HEAD"], cwd=repo_dir, timeout=5)
    if ahead.returncode != 0:
        # Upstream branch doesn't exist yet -> initial commit still needs push
        return True
    try:
        return int(ahead.stdout.strip() or "0") > 0
    except ValueError:
        return False


def publish_to_github_pages(
    config: Dict[str, Any],
    *,
    public_html_path: Optional[Path] = None,
    timeout_seconds: int = 25,
) -> Dict[str, Any]:
    """Copy public index.html to <GITHUB_PAGES_REPO_DIR>/docs/index.html and push if changed."""
    gh = resolve_github_pages_config(config)
    pages_url = gh["url"]
    repo_dir_str = gh["repo_dir"]

    if not repo_dir_str:
        return {"status": "skipped", "published": False, "reason": "GITHUB_PAGES_REPO_DIR not set in .env", "url": pages_url}

    repo_dir = Path(repo_dir_str).expanduser()
    if not (repo_dir / ".git").exists():
        msg = f"Not a git repository: {repo_dir}"
        logger.warning("GitHub Pages publish skipped: %s", msg)
        return {"status": "error", "published": False, "error": msg, "url": pages_url}

    src_html = public_html_path or DEFAULT_LOCAL_DASHBOARD
    if not src_html.exists():
        msg = f"Public HTML not found at {src_html}"
        logger.warning("GitHub Pages publish skipped: %s", msg)
        return {"status": "error", "published": False, "error": msg, "url": pages_url}

    docs_dir = repo_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    dest_html = docs_dir / "index.html"
    dest_manifest = docs_dir / "manifest.json"
    dest_summary = docs_dir / "summary.json"
    dest_sw = docs_dir / "sw.js"
    src_manifest = src_html.parent / "manifest.json"
    src_summary = src_html.parent / "summary.json"
    src_sw = src_html.parent / "sw.js"
    nojekyll = docs_dir / ".nojekyll"

    try:
        new_bytes = src_html.read_bytes()
        old_bytes = dest_html.read_bytes() if dest_html.exists() else None
        content_changed = old_bytes != new_bytes
        if content_changed:
            shutil.copyfile(src_html, dest_html)

        for src_asset, dest_asset in (
            (src_manifest, dest_manifest),
            (src_summary, dest_summary),
            (src_sw, dest_sw),
        ):
            if src_asset.exists():
                new_a = src_asset.read_bytes()
                old_a = dest_asset.read_bytes() if dest_asset.exists() else None
                if old_a != new_a:
                    shutil.copyfile(src_asset, dest_asset)
                    content_changed = True

        created_nojekyll = False
        if not nojekyll.exists():
            nojekyll.write_text("", encoding="utf-8")
            created_nojekyll = True

        # Check git status to see if anything in docs/ changed or if repo has no commits yet
        st = _run_git(["status", "--porcelain", "docs/"], cwd=repo_dir, timeout=10)
        if st.returncode != 0:
            err = (st.stderr or st.stdout).strip()
            logger.warning("git status failed in %s: %s", repo_dir, err)
            return {"status": "error", "published": False, "error": err, "url": pages_url}

        if not st.stdout.strip() and not content_changed and not created_nojekyll:
            if not _has_unpushed_commits(repo_dir):
                return {
                    "status": "unchanged",
                    "published": False,
                    "dest": str(dest_html),
                    "url": pages_url,
                }
            # Retry pushing previously committed unpushed updates
            push_res = _run_git(["push", "-u", "origin", "HEAD"], cwd=repo_dir, timeout=timeout_seconds)
            if push_res.returncode == 0:
                return {"status": "published", "published": True, "dest": str(dest_html), "url": pages_url}
            err = (push_res.stderr or push_res.stdout).strip()
            logger.warning("GitHub Pages git push retry failed (gracefully continuing): %s", err)
            return {
                "status": "committed_push_failed",
                "published": False,
                "dest": str(dest_html),
                "url": pages_url,
                "error": err,
            }

        add_targets = ["docs/index.html"]
        if dest_manifest.exists():
            add_targets.append("docs/manifest.json")
        if dest_summary.exists():
            add_targets.append("docs/summary.json")
        if dest_sw.exists():
            add_targets.append("docs/sw.js")
        if nojekyll.exists():
            add_targets.append("docs/.nojekyll")
        add_res = _run_git(["add", *add_targets], cwd=repo_dir, timeout=10)
        if add_res.returncode != 0:
            err = (add_res.stderr or add_res.stdout).strip()
            logger.warning("git add failed: %s", err)
            return {"status": "error", "published": False, "error": err, "url": pages_url}

        # Confirm staged diff exists before committing
        diff_res = _run_git(["diff", "--cached", "--quiet"], cwd=repo_dir, timeout=10)
        if diff_res.returncode == 0:
            return {
                "status": "unchanged",
                "published": False,
                "dest": str(dest_html),
                "url": pages_url,
            }

        commit_res = _run_git(["commit", "-m", "Daily deals update"], cwd=repo_dir, timeout=15)
        if commit_res.returncode != 0:
            err = (commit_res.stderr or commit_res.stdout).strip()
            logger.warning("git commit failed: %s", err)
            return {"status": "error", "published": False, "error": err, "url": pages_url}

        push_res = _run_git(["push", "-u", "origin", "HEAD"], cwd=repo_dir, timeout=timeout_seconds)
        if push_res.returncode != 0:
            err = (push_res.stderr or push_res.stdout).strip()
            logger.warning("GitHub Pages git push failed (gracefully continuing): %s", err)
            return {
                "status": "committed_push_failed",
                "published": False,
                "dest": str(dest_html),
                "url": pages_url,
                "error": err,
            }

        return {
            "status": "published",
            "published": True,
            "dest": str(dest_html),
            "url": pages_url,
        }
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("GitHub Pages publish failed gracefully (offline/timeout): %s", exc)
        return {
            "status": "offline_or_timeout",
            "published": False,
            "dest": str(dest_html),
            "url": pages_url,
            "error": str(exc),
        }
