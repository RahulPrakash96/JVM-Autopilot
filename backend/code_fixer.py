"""
AI-powered code fixer.

Given a completed JVM analysis and a local repo path, selects the most relevant
source files, asks Claude to generate fixes, applies them, and raises a GitHub PR.
"""

import json
import logging
import re
from pathlib import Path
from urllib.parse import quote

import anthropic
import httpx

from .config import settings

logger = logging.getLogger(__name__)

_MAX_FILES = 25
_MAX_FILE_CHARS = 60_000
_MAX_TOTAL_CHARS = 400_000  # ~100K tokens for code

_SYSTEM_PROMPT = """\
You are an expert Java engineer. You have been given a JVM analysis report \
(findings, root cause, recommendations) and the relevant source files from \
the affected service.

First, decide whether a code fix is actually needed:
- If the analysis shows the application is healthy, the issue is environmental \
(e.g. OOM due to a one-off traffic spike, GC tuning only, infra issue), or the \
recommendations are purely operational with no code changes required, return:
  {"no_fix_needed": true, "reason": "<one sentence explaining why no code change is needed>"}

- If code changes ARE needed, return:
{
  "branch_name": "fix/jvm-<short-slug-describing-fix>",
  "pr_title": "<concise title under 70 chars>",
  "pr_body": "<markdown PR body: ## Summary, ## Root Cause, ## Changes made>",
  "changes": [
    {"path": "<path relative to repo root>", "content": "<full new file content>"}
  ]
}

Rules:
- Only change what is necessary to fix the identified issues — no unrelated refactoring
- Each change must directly address a specific finding or recommendation
- Preserve existing code style, imports, and formatting conventions
- If a fix requires a new dependency, note it in pr_body but do not modify build files unless essential
- Return ONLY the JSON object — no markdown fences, no preamble, no trailing text"""


# ── File selection ────────────────────────────────────────────────────────────

_BUILD_FILES = {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle"}
_CONFIG_PATTERNS = ["application.yml", "application.yaml", "application.properties",
                    "logback.xml", "log4j2.xml"]
_SKIP_DIRS = {".git", ".idea", "target", "build", "out", ".gradle", "node_modules",
              "__pycache__", ".venv"}
_CODE_EXTS = {".java", ".kt", ".scala", ".xml", ".yml", ".yaml", ".properties"}


# ── GitHub path helpers ───────────────────────────────────────────────────────

def _is_github_path(repo_path: str) -> bool:
    """Return True if path looks like 'owner/repo:dir/subdir' or 'owner/repo'."""
    return not repo_path.startswith("/") and not repo_path.startswith("~") and "/" in repo_path


def _parse_github_path(repo_path: str) -> tuple[str, str]:
    """
    Parse 'owner/repo:path/in/repo' → ('owner/repo', 'path/in/repo').
    'owner/repo' without colon → ('owner/repo', '').
    """
    if ":" in repo_path:
        slug, subpath = repo_path.split(":", 1)
        return slug.strip(), subpath.strip("/")
    return repo_path.strip(), ""


def _github_api_headers(token: str | None = None) -> dict:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _find_subtree_sha(slug: str, subpath: str, branch: str, headers: dict) -> str | None:
    """
    Walk the path components from the root tree to find the SHA of the subtree at subpath.
    Avoids fetching the entire monorepo tree recursively.
    """
    current_sha = branch  # start from branch name; GitHub accepts branch as tree ref
    parts = [p for p in subpath.split("/") if p]
    for i, part in enumerate(parts):
        url = f"https://api.github.com/repos/{slug}/git/trees/{current_sha}"
        try:
            r = httpx.get(url, headers=headers, timeout=15)
            r.raise_for_status()
        except Exception as exc:
            logger.warning("GitHub tree walk failed at %s (step %s): %s", current_sha, part, exc)
            return None
        entries = {e["path"]: e for e in r.json().get("tree", [])}
        if part not in entries:
            logger.warning("Path component '%s' not found in tree %s", part, current_sha)
            return None
        current_sha = entries[part]["sha"]
    return current_sha


def _fetch_github_tree(slug: str, subpath: str, token: str | None, branch_override: str = "") -> list[dict]:
    """
    Return flat list of file entries under subpath.
    Navigates to the specific subtree SHA to avoid monorepo truncation limits.
    """
    headers = _github_api_headers(token)

    # Determine which branch to read from
    if branch_override:
        source_branch = branch_override
    else:
        try:
            r = httpx.get(f"https://api.github.com/repos/{slug}", headers=headers, timeout=15)
            r.raise_for_status()
            source_branch = r.json().get("default_branch", "main")
        except Exception as exc:
            logger.warning("GitHub repo info failed for %s: %s", slug, exc)
            return []

    logger.info("Reading source from %s branch '%s' path '%s'", slug, source_branch, subpath or '/')

    # Navigate to the specific subtree SHA (avoids full-repo truncation)
    if subpath:
        subtree_sha = _find_subtree_sha(slug, subpath, source_branch, headers)
        if not subtree_sha:
            return []
    else:
        subtree_sha = source_branch

    # Fetch only the subtree recursively
    try:
        tree_url = f"https://api.github.com/repos/{slug}/git/trees/{subtree_sha}?recursive=1"
        r = httpx.get(tree_url, headers=headers, timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get("truncated"):
            logger.warning("GitHub tree truncated for %s/%s — results may be partial", slug, subpath)
        tree = data.get("tree", [])
    except Exception as exc:
        logger.warning("GitHub tree fetch failed for %s/%s: %s", slug, subpath, exc)
        return []

    results = []
    for entry in tree:
        if entry.get("type") != "blob":
            continue
        rel_path = entry["path"]
        full_path = f"{subpath}/{rel_path}" if subpath else rel_path
        suffix = "." + rel_path.rsplit(".", 1)[-1] if "." in rel_path else ""
        if suffix not in _CODE_EXTS:
            continue
        name = rel_path.rsplit("/", 1)[-1]
        if any(part in _SKIP_DIRS for part in rel_path.split("/")):
            continue
        results.append({"path": full_path, "name": name, "size": entry.get("size", 0)})

    logger.info("GitHub tree: found %d files under %s/%s", len(results), slug, subpath)
    return results


def _fetch_github_file_content(slug: str, path: str, token: str | None) -> str | None:
    """Fetch raw content of a single file from GitHub."""
    headers = _github_api_headers(token)
    url = f"https://api.github.com/repos/{slug}/contents/{quote(path)}"
    try:
        r = httpx.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        data = r.json()
        if data.get("encoding") == "base64":
            import base64
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        return data.get("content", "")
    except Exception as exc:
        logger.warning("GitHub file fetch failed %s/%s: %s", slug, path, exc)
        return None


def _select_github_files(
    slug: str, subpath: str, terms: list[str], token: str | None, branch_override: str = ""
) -> list[tuple[str, str, str]]:
    """
    Return list of (display_path, rel_path, content) for the most relevant files.
    display_path = full path within repo, rel_path = path relative to subpath.
    """
    entries = _fetch_github_tree(slug, subpath, token, branch_override=branch_override)
    if not entries:
        return []

    priority = []
    candidates = []
    for e in entries:
        name = e["name"]
        if e["size"] > 200_000:
            continue
        if name in _BUILD_FILES or any(name == c for c in _CONFIG_PATTERNS):
            priority.append(e)
        else:
            candidates.append(e)

    # Score candidates by term matches in path name (cheap, no network)
    def _path_score(e: dict) -> int:
        return sum(1 for t in terms if t.lower() in e["path"].lower())

    scored = sorted(candidates, key=_path_score, reverse=True)
    ordered = priority + scored

    results = []
    total_chars = 0
    for e in ordered:
        if len(results) >= _MAX_FILES:
            break
        content = _fetch_github_file_content(slug, e["path"], token)
        if content is None:
            continue
        if len(content) > _MAX_FILE_CHARS:
            content = content[:_MAX_FILE_CHARS] + "\n... [truncated]"
        if total_chars + len(content) > _MAX_TOTAL_CHARS:
            break
        # rel_path = path relative to subpath
        rel = e["path"][len(subpath):].lstrip("/") if subpath else e["path"]
        results.append((e["path"], rel, content))
        total_chars += len(content)

    logger.info("GitHub: selected %d files (%d chars) from %s/%s",
                len(results), total_chars, slug, subpath)
    return results


def _extract_terms(analysis: dict) -> list[str]:
    """Pull class names, method names, and keywords from findings + recommendations."""
    text = " ".join([
        analysis.get("root_cause", ""),
        analysis.get("thread_analysis", ""),
        " ".join(f.get("title", "") + " " + f.get("description", "")
                 for f in analysis.get("findings", [])),
        " ".join(analysis.get("recommendations", [])),
    ])
    # Java class names (CamelCase words) and meaningful keywords
    classes = re.findall(r'\b[A-Z][a-zA-Z]{3,}\b', text)
    keywords = re.findall(r'\b(?:connection|pool|thread|cache|leak|queue|buffer|'
                          r'executor|scheduler|datasource|session|transaction|'
                          r'listener|handler|factory|service|client|manager)\b',
                          text, re.IGNORECASE)
    seen: set[str] = set()
    terms: list[str] = []
    for t in classes + keywords:
        if t.lower() not in seen:
            seen.add(t.lower())
            terms.append(t)
    return terms[:40]


def _score_file(path: Path, terms: list[str]) -> int:
    """Count how many search terms appear in a file."""
    try:
        content = path.read_text(errors="replace")
        return sum(1 for t in terms if t.lower() in content.lower())
    except Exception:
        return 0


def select_files(repo_paths: list[str], analysis: dict, source_branch: str = "") -> list[tuple[Path, str]]:
    """
    Return a list of (path, content) tuples for the most relevant files across all repos.
    repo_paths can be local filesystem paths OR GitHub paths like 'owner/repo:subdir'.
    source_branch: if set, read from this branch instead of the repo's default branch.
    """
    terms = _extract_terms(analysis)
    logger.info("Searching %d repo(s) with %d terms: %s", len(repo_paths), len(terms), terms[:10])

    # GitHub paths — return (Path(display_path), content) with a synthetic Path
    github_results: list[tuple[Path, str]] = []
    for repo_path in repo_paths:
        if _is_github_path(repo_path):
            slug, subpath = _parse_github_path(repo_path)
            token = settings.github_token or None
            for full_path, _rel, content in _select_github_files(slug, subpath, terms, token, branch_override=source_branch):
                github_results.append((Path(full_path), content))

    if github_results:
        return github_results

    # Fallback: local filesystem (original logic)
    priority: list[Path] = []
    candidates: list[Path] = []

    for repo_path in repo_paths:
        root = Path(repo_path)
        if not root.exists():
            logger.warning("Repo path not found: %s", repo_path)
            continue
        for p in root.rglob("*"):
            if p.is_dir():
                continue
            if any(part in _SKIP_DIRS for part in p.parts):
                continue
            if p.suffix not in _CODE_EXTS:
                continue
            if p.stat().st_size > 200_000:
                continue
            if p.name in _BUILD_FILES or any(p.name == c for c in _CONFIG_PATTERNS):
                priority.append(p)
            else:
                candidates.append(p)

    scored = sorted(candidates, key=lambda p: _score_file(p, terms), reverse=True)
    selected = priority + scored

    results: list[tuple[Path, str]] = []
    total_chars = 0
    for p in selected:
        if len(results) >= _MAX_FILES:
            break
        try:
            content = p.read_text(errors="replace")
            if len(content) > _MAX_FILE_CHARS:
                content = content[:_MAX_FILE_CHARS] + "\n... [truncated]"
            if total_chars + len(content) > _MAX_TOTAL_CHARS:
                break
            results.append((p, content))
            total_chars += len(content)
        except Exception:
            continue

    logger.info("Selected %d files (%d chars) from %d repo(s)", len(results), total_chars, len(repo_paths))
    return results


# ── Claude interaction ────────────────────────────────────────────────────────

async def generate_fixes(
    job_id: str,
    repo_paths: list[str],
    analysis: dict,
    source_branch: str = "",
) -> dict:
    """Ask Claude to generate code fixes. Returns the parsed JSON response."""
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

    file_pairs = select_files(repo_paths, analysis, source_branch=source_branch)
    if not file_pairs:
        raise ValueError(f"No relevant source files found in {repo_paths}")

    roots = [Path(p) for p in repo_paths]
    def _rel(p: Path) -> str:
        # For GitHub paths, the Path is already the display path within repo
        for r in roots:
            if _is_github_path(str(r)):
                _, subpath = _parse_github_path(str(r))
                s = str(p)
                if subpath and s.startswith(subpath + "/"):
                    return s[len(subpath) + 1:]
                return s
            try:
                return str(p.relative_to(r))
            except ValueError:
                continue
        return str(p)

    file_blocks: list[dict] = []
    for path, content in file_pairs:
        rel = _rel(path)
        file_blocks.append({
            "type": "text",
            "text": f"=== {rel} ===\n{content}\n",
        })
    if file_blocks:
        file_blocks[-1]["cache_control"] = {"type": "ephemeral"}

    analysis_text = json.dumps({
        "root_cause": analysis.get("root_cause"),
        "findings": analysis.get("findings"),
        "recommendations": analysis.get("recommendations"),
        "thread_analysis": analysis.get("thread_analysis"),
    }, indent=2)

    response = await client.messages.create(
        model="claude-opus-4-7",
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=[{"type": "text", "text": _SYSTEM_PROMPT,
                 "cache_control": {"type": "ephemeral"}}],
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": f"JVM Analysis for job {job_id}:\n\n{analysis_text}"},
                {"type": "text", "text": f"\nSource files from the service repo ({len(file_pairs)} files):"},
                *file_blocks,
                {"type": "text", "text": (
                    "Generate the code fixes now. "
                    "Your entire response must be a single raw JSON object starting with { and ending with }. "
                    "Do not include any text, explanation, or markdown before or after the JSON."
                )},
            ],
        }],
    )

    # Collect all text blocks (skip thinking blocks), join them
    raw_parts: list[str] = []
    for block in response.content:
        if block.type == "text":
            raw_parts.append(block.text)
    raw = "".join(raw_parts).strip()

    # Strip markdown fences if Claude wrapped the JSON anyway
    if raw.startswith("```"):
        raw = re.sub(r"^```[^\n]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw.rstrip())

    # Extract JSON object if there's any leading/trailing prose
    if not raw.startswith("{"):
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            raw = match.group(0)

    logger.info("Code fixer response: %d output tokens", response.usage.output_tokens)

    # Detect truncation (adaptive thinking consumes tokens from the same budget)
    if response.usage.output_tokens >= 15800:
        logger.warning(
            "Code fixer response hit token limit (%d tokens) — JSON may be truncated",
            response.usage.output_tokens,
        )

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Attempt to salvage a truncated response — find the largest valid JSON prefix
        decoder = json.JSONDecoder()
        try:
            obj, _ = decoder.raw_decode(raw)
            logger.warning("Code fixer: recovered partial JSON from truncated response")
            # Ensure at minimum the PR metadata is present; changes may be incomplete
            if "branch_name" not in obj and "no_fix_needed" not in obj:
                raise ValueError(f"Claude returned non-JSON: {raw[:500]}")
            return obj
        except Exception:
            raise ValueError(f"Claude returned non-JSON: {raw[:500]}")


# ── Apply changes + raise PR (pure GitHub REST API, no local git) ─────────────

def apply_and_raise_pr(repo_path: str, fix: dict) -> str:
    """
    Create a branch, commit all file changes, and raise a GitHub PR — entirely
    via the GitHub REST API. No local git clone required.

    repo_path can be 'owner/repo:subpath' or 'owner/repo'.
    Returns the PR URL.
    """
    from .config import settings as _settings

    token = _settings.github_token
    base_branch = _settings.github_base_branch

    if not token:
        raise RuntimeError("GITHUB_TOKEN is not configured — cannot raise PR")

    slug, _subpath = _parse_github_path(repo_path)
    branch = fix["branch_name"]
    changes: list[dict] = fix.get("changes", [])

    if not changes:
        raise ValueError("No code changes were generated")

    headers = _github_api_headers(token)

    # 1. Get base branch SHA
    r = httpx.get(f"https://api.github.com/repos/{slug}/git/ref/heads/{base_branch}",
                  headers=headers, timeout=15)
    r.raise_for_status()
    base_sha = r.json()["object"]["sha"]
    logger.info("Base branch %s SHA: %s", base_branch, base_sha[:10])

    # 2. Get base tree SHA from the commit
    r = httpx.get(f"https://api.github.com/repos/{slug}/git/commits/{base_sha}",
                  headers=headers, timeout=15)
    r.raise_for_status()
    base_tree_sha = r.json()["tree"]["sha"]

    # 3. Create blobs for each changed file
    tree_items = []
    for change in changes:
        import base64 as _b64
        blob_payload = {
            "content": _b64.b64encode(change["content"].encode()).decode(),
            "encoding": "base64",
        }
        r = httpx.post(f"https://api.github.com/repos/{slug}/git/blobs",
                       headers=headers, json=blob_payload, timeout=30)
        r.raise_for_status()
        blob_sha = r.json()["sha"]
        tree_items.append({
            "path": change["path"],
            "mode": "100644",
            "type": "blob",
            "sha": blob_sha,
        })
        logger.info("Created blob for %s", change["path"])

    # 4. Create a new tree on top of base tree
    r = httpx.post(f"https://api.github.com/repos/{slug}/git/trees",
                   headers=headers,
                   json={"base_tree": base_tree_sha, "tree": tree_items},
                   timeout=30)
    r.raise_for_status()
    new_tree_sha = r.json()["sha"]

    # 5. Create a commit
    r = httpx.post(f"https://api.github.com/repos/{slug}/git/commits",
                   headers=headers,
                   json={
                       "message": fix["pr_title"],
                       "tree": new_tree_sha,
                       "parents": [base_sha],
                   },
                   timeout=15)
    r.raise_for_status()
    new_commit_sha = r.json()["sha"]
    logger.info("Created commit %s", new_commit_sha[:10])

    # 6. Create the branch ref
    r = httpx.post(f"https://api.github.com/repos/{slug}/git/refs",
                   headers=headers,
                   json={"ref": f"refs/heads/{branch}", "sha": new_commit_sha},
                   timeout=15)
    r.raise_for_status()
    logger.info("Created branch %s", branch)

    # 7. Create the PR
    r = httpx.post(f"https://api.github.com/repos/{slug}/pulls",
                   headers=headers,
                   json={
                       "title": fix["pr_title"],
                       "body": fix["pr_body"],
                       "head": branch,
                       "base": base_branch,
                   },
                   timeout=15)
    r.raise_for_status()
    pr_url = r.json()["html_url"]
    logger.info("PR raised: %s", pr_url)
    return pr_url
