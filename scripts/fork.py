#!/usr/bin/env python3
"""Prune, validate, and replay the single integration-fork commit. No implicit pushes."""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
GENERATED = re.compile(r"^integrations/(?:claude-code|cursor|codex|kimi|antigravity|mem0-agent)-plugin/(?:core|skills)/")


class ForkError(RuntimeError):
    pass


class ReplayConflict(ForkError):
    def __init__(self, message: str, conflicts: list[str]):
        super().__init__(message)
        self.conflicts = conflicts


def run(*args: str, cwd: Path = ROOT, data: bytes | None = None, env: dict | None = None) -> bytes:
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True, check=False, env=env)
    if result.returncode:
        output = (result.stdout + result.stderr).decode(errors="replace")[-16000:]
        raise ForkError(f"Command failed: {' '.join(args)}\n{output}")
    return result.stdout


def git(*args: str, cwd: Path = ROOT, data: bytes | None = None, env: dict | None = None) -> str:
    return run("git", *args, cwd=cwd, data=data, env=env).decode().strip()


def config(root: Path = ROOT) -> dict:
    return json.loads((root / "fork.json").read_text(encoding="utf-8"))


def retained(path: str, cfg: dict) -> bool:
    return any(path == rule or (rule.endswith("/") and path.startswith(rule)) for rule in cfg["keep"])


def tracked(root: Path) -> list[str]:
    return run("git", "ls-files", "-z", cwd=root).decode().rstrip("\0").split("\0")


def prune(root: Path, cfg: dict, *, check: bool = False) -> list[str]:
    removed = [path for path in tracked(root) if path and not retained(path, cfg)]
    if check:
        if removed:
            raise ForkError("Unretained tracked files:\n" + "\n".join(removed))
        return []
    # Delete only exact tracked files inside this checkout; preserve local tooling/untracked work.
    resolved_root = root.resolve()
    for name in removed:
        path = root / name
        if not path.resolve().is_relative_to(resolved_root):
            raise ForkError(f"Unsafe prune path: {name}")
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():  # submodule: remove the index entry, never recursively erase local contents
            continue
    if removed:
        run("git", "update-index", "--force-remove", "-z", "--stdin", cwd=root,
            data=("\0".join(removed) + "\0").encode())
    return removed


def semver(version: str) -> tuple:
    match = SEMVER.fullmatch(version)
    if not match:
        raise ForkError(f"Invalid semantic version: {version}")
    major, minor, patch, pre, _ = match.groups()
    if pre and any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in pre.split(".")):
        raise ForkError(f"Invalid semantic version: {version}")
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part) for part in pre.split(".")) if pre else ()
    return int(major), int(minor), int(patch), 1 if pre is None else 0, identifiers


def release_package(tag: str, cfg: dict) -> tuple[str, dict, str, str]:
    for group, package in cfg["packages"].items():
        if tag.startswith(package["prefix"]):
            version = tag[len(package["prefix"]):]
            semver(version)
            pre = SEMVER.fullmatch(version).group(4)
            dist_tag = "selfhosted" if re.search(r"-selfhosted\.[1-9]\d*$", version) else (
                ("next" if pre.split(".", 1)[0].isdigit() else pre.split(".", 1)[0]) if pre else "latest")
            return group, package, version, dist_tag
    raise ForkError(f"Not a retained integration release: {tag}")


def release_plan(cfg: dict, tags: dict[str, str], published: set[str]) -> list[dict]:
    plan = []
    for tag, commit in tags.items():
        try:
            group, package, version, dist_tag = release_package(tag, cfg)
        except ForkError:
            continue
        if "-selfhosted." in version or semver(version) < semver(package["floor"]) or tag in published:
            continue
        plan.append({"group": group, "tag": tag, "upstream": commit, "version": version, "dist_tag": dist_tag})
    return sorted(plan, key=lambda item: (item["group"], semver(item["version"])))


def fetch_upstream(root: Path, cfg: dict) -> dict[str, str]:
    before = refs(root, "refs/remotes/upstream-tags/")
    # Upstream tags live in their own namespace, never overwrite immutable fork tags.
    git("fetch", "--prune", "--no-tags", cfg["upstream"],
        "+refs/heads/main:refs/remotes/upstream/main", "refs/tags/*:refs/remotes/upstream-tags/*", cwd=root)
    after = refs(root, "refs/remotes/upstream-tags/")
    for tag, oid in before.items():
        if tag not in after or after[tag] != oid:
            raise ForkError(f"Upstream tag changed: {tag}; inspect and recover manually")
    return {tag: git("rev-parse", f"refs/remotes/upstream-tags/{tag}^{{commit}}", cwd=root) for tag in after}


def refs(root: Path, prefix: str) -> dict[str, str]:
    output = git("for-each-ref", "--format=%(refname) %(objectname)", prefix, cwd=root)
    return {line.split()[0][len(prefix):]: line.split()[1] for line in output.splitlines()}


def validate_release(root: Path, cfg: dict, tag: str, ref: str = "HEAD") -> dict:
    group, package, version, dist_tag = release_package(tag, cfg)
    manifest = json.loads(git("show", f"{ref}:{package['directory']}/package.json", cwd=root))
    if manifest["name"] != package["name"] or manifest["version"] != version:
        raise ForkError(f"Package name/version does not match {tag}")
    parents = git("rev-list", "--parents", "-n", "1", ref, cwd=root).split()
    if len(parents) != 2:
        raise ForkError("Release must contain exactly one fork commit over its upstream base")
    base_tag = re.sub(r"-selfhosted\.[1-9]\d*$", "", tag)
    expected = git("rev-parse", f"refs/remotes/upstream-tags/{base_tag}^{{commit}}", cwd=root)
    if parents[1] != expected:
        raise ForkError("Release parent is not its exact upstream tag")
    return {"group": group, "directory": package["directory"], "name": manifest["name"],
            "version": version, "dist_tag": dist_tag, "tag": tag, "source": parents[0], "upstream": expected}


def compatibility_tools() -> tuple[str, str, str, str]:
    names = ("FORK_PYTHON_310", "FORK_PYTHON_311", "FORK_NODE20_BIN", "FORK_NODE22_BIN")
    values = tuple(os.environ.get(name, "") for name in names)
    if not all(values):
        raise ForkError("Ref updates require compatibility tooling: " + ", ".join(names))
    return values


def verify_compatibility(root: Path) -> None:
    py310, py311, node20, node22 = compatibility_tools()
    for executable, version in ((py310, "3.10"), (py311, "3.11")):
        actual = run(executable, "-c", "import sys; print('.'.join(map(str,sys.version_info[:2])))", cwd=root).decode().strip()
        if actual != version:
            raise ForkError(f"Expected Python {version}, got {actual}")
    run(py310, "-m", "pytest", "-q", "integrations/claude-code-plugin/tests/test_memory_core.py",
        "integrations/claude-code-plugin/tests/test_telemetry.py", "integrations/agent-plugin-core/tests/test_remote.py", cwd=root)
    run(py311, "integrations/agent-plugin-core/conformance/run.py", "--group", "python-bundles",
        "--group", "python-tests", "--report", ".fork-artifacts/python311.json", cwd=root)
    for version, directory in (("20", node20), ("22", node22)):
        environment = {**os.environ, "PATH": directory + os.pathsep + os.environ.get("PATH", "")}
        actual = run("node", "--version", cwd=root, env=environment).decode().strip()
        if not actual.startswith(f"v{version}."):
            raise ForkError(f"Expected Node {version}, got {actual}")
        command = [sys.executable, "integrations/agent-plugin-core/conformance/run.py", "--report", f".fork-artifacts/node{version}.json"]
        groups = ["openclaw", "opencode", "pi-agent", "deepseek"]
        if version == "22":
            groups.insert(0, "typescript-core")
        for group in groups:
            command += ["--group", group]
        run(*command, cwd=root, env=environment)


def pack_archives(root: Path, cfg: dict) -> None:
    for group, package in cfg["packages"].items():
        destination = root / ".fork-artifacts" / "packed" / group
        destination.mkdir(parents=True, exist_ok=True)
        command = ("bun", "pm", "pack", "--destination", str(destination)) if group == "opencode" else (
            "pnpm", "pack", "--pack-destination", str(destination))
        run(*command, cwd=root / package["directory"])
        manifest = json.loads((root / package["directory"] / "package.json").read_text())
        archives = list(destination.glob("*.tgz"))
        if len(archives) != 1:
            raise ForkError(f"Expected one packed archive for {group}")
        verify_archive(archives[0], manifest)


def verify(root: Path, *, install: bool = False) -> None:
    cfg = config(root)
    prune(root, cfg, check=True)
    for package in cfg["packages"].values():
        manifest = json.loads((root / package["directory"] / "package.json").read_text())
        if manifest["name"] != package["name"]:
            raise ForkError(f"Unexpected package name: {manifest['name']}")
        semver(manifest["version"])
    command = [sys.executable, "integrations/agent-plugin-core/conformance/run.py", "--report", ".fork-artifacts/conformance.json"]
    if install:
        command.append("--install")
    run(*command, cwd=root)
    if any(os.environ.get(name) for name in ("FORK_PYTHON_310", "FORK_PYTHON_311", "FORK_NODE20_BIN", "FORK_NODE22_BIN")):
        verify_compatibility(root)
    pack_archives(root, cfg)
    run(sys.executable, "-m", "pytest", "-q", "scripts/test_fork.py", cwd=root)
    run(sys.executable, "-m", "ruff", "check", "scripts", "integrations/agent-plugin-core", cwd=root)
    run(sys.executable, "scripts/check-llms-txt-coverage.py", cwd=root)


def replay(root: Path, cfg: dict, fork: str, base: str, *, tag: str | None = None,
           validate: bool = True, resolved: str | None = None) -> str:
    fork = git("rev-parse", fork, cwd=root)
    base = git("rev-parse", base, cwd=root)
    parents = git("rev-list", "--parents", "-n", "1", fork, cwd=root).split()
    if len(parents) != 2:
        raise ForkError("Fork tip must be a single commit with one upstream parent")
    old_base = parents[1]
    paths = [path for path in git("diff", "--name-only", old_base, fork, cwd=root).splitlines()
             if retained(path, cfg) and not GENERATED.match(path)]
    patch = run("git", "diff", "--binary", "--full-index", old_base, fork, "--", *paths, cwd=root) if paths else b""
    incoming = review_base(root, cfg, {"fork": fork, "upstream": base, "tag": tag})
    with tempfile.TemporaryDirectory(prefix="mem0-fork-") as temporary:
        work = Path(temporary) / "checkout"
        git("worktree", "add", "--detach", str(work), incoming, cwd=root)
        try:
            if resolved:
                git("read-tree", "--reset", "-u", f"{resolved}^{{tree}}", cwd=work)
                run("git", "diff", "--check", base, resolved, cwd=work)
            else:
                run("git", "cherry-pick", "--no-commit", fork, cwd=work)
            prune(work, config(work) if resolved else cfg)
            builder = work / "integrations/agent-plugin-core/build/build.py"
            if builder.is_file():
                for host in ("claude-code", "cursor", "codex", "kimi", "antigravity"):
                    run(sys.executable, str(builder), host, "--kind", "native", "--sync", cwd=work)
                run(sys.executable, str(builder), "mem0-agent-plugin", "--kind", "portable", "--sync", cwd=work)
            if tag and "-selfhosted." in tag:
                _, package, version, _ = release_package(tag, cfg)
                path = work / package["directory"] / "package.json"
                manifest = json.loads(path.read_text())
                manifest["version"] = version
                path.write_text(json.dumps(manifest, indent=2) + "\n")
                if package["directory"].endswith("openclaw"):
                    path = work / package["directory"] / "openclaw.plugin.json"
                    manifest = json.loads(path.read_text())
                    manifest["version"] = version
                    path.write_text(json.dumps(manifest, indent=2) + "\n")
            if tag:
                _, package, version, _ = release_package(tag, cfg)
                manifest = json.loads((work / package["directory"] / "package.json").read_text())
                if manifest["version"] != version or manifest["name"] != package["name"]:
                    raise ForkError("Upstream tag and patched package version/name disagree")
            if validate:
                git("add", "-A", cwd=work)
                verify(work, install=True)
                run("pre-commit", "run", cwd=work)
            git("add", "-A", cwd=work)
            tree = git("write-tree", cwd=work)
            # Preserve the original message and identity; parent is EXACTLY the selected upstream commit.
            message = git("show", "-s", "--format=%B", fork, cwd=root) + "\n"
            patched = snapshot(root, tree, base, fork, message)
            if git("rev-parse", f"{patched}^", cwd=root) != base:
                raise ForkError("Invalid replay parent")
            return patched
        except Exception as error:
            directory = root / ".fork-artifacts"
            directory.mkdir(exist_ok=True)
            request_id = review_branches({"fork": fork, "upstream": base, "tag": tag})[0].rsplit("/", 1)[1]
            diagnostic = directory / f"replay-{request_id}.json"
            diagnostic.write_text(json.dumps({
                "fork": fork, "upstream": base, "tag": tag, "error": str(error),
                "status": git("status", "--porcelain", cwd=work),
                "conflicts": git("diff", "--name-only", "--diff-filter=U", cwd=work),
                "recovery": "Resolve conflicts in the generated PR and merge into its temporary base; retry validation failures after inspecting diagnostics. Never move existing release tags.",
            }, indent=2) + "\n")
            (directory / f"replay-{request_id}.patch").write_bytes(patch)
            conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=work).splitlines()
            if conflicts:
                raise ReplayConflict(f"{error}\nRecovery diagnostics: {diagnostic}", conflicts) from error
            raise ForkError(f"{error}\nRecovery diagnostics: {diagnostic}") from error
        finally:
            git("worktree", "remove", "--force", str(work), cwd=root)


def snapshot(root: Path, tree: str, parent: str, source: str, message: str, *, extra_parent: str | None = None) -> str:
    identity = git("show", "-s", "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI", source, cwd=root).split("\0")
    names = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE")
    parents = ["-p", parent]
    if extra_parent and extra_parent != parent:
        parents += ["-p", extra_parent]
    return git("commit-tree", tree, *parents, cwd=root, data=message.encode(), env={**os.environ, **dict(zip(names, identity))})


def review_branches(request: dict) -> tuple[str, str]:
    identity = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:20]
    return f"fork-sync/base/{identity}", f"fork-sync/resolve/{identity}"


def review_base(root: Path, cfg: dict, request: dict) -> str:
    """Make sibling branches so GitHub shows true conflicts even for an older target."""
    old_base = git("rev-parse", request["fork"] + "^", cwd=root)
    paths = [path for path in git("diff", "--no-renames", "--name-only", old_base, request["upstream"], cwd=root).splitlines()
             if retained(path, cfg) and not GENERATED.match(path)]
    patch = run("git", "diff", "--no-renames", "--binary", "--full-index", old_base, request["upstream"], "--", *paths, cwd=root) if paths else b""
    with tempfile.TemporaryDirectory(prefix="mem0-review-") as temporary:
        work = Path(temporary) / "checkout"
        git("worktree", "add", "--detach", str(work), old_base, cwd=root)
        try:
            if patch:
                run("git", "apply", "--index", "-", cwd=work, data=patch)
            prune(work, cfg)
            git("add", "-A", cwd=work)
            tree = git("write-tree", cwd=work)
            # Both upstream revisions stay reachable even if upstream later rewrites main.
            return snapshot(root, tree, old_base, request["fork"], "chore: prepare upstream conflict review\n\n" + json.dumps(request, sort_keys=True) + "\n",
                            extra_parent=request["upstream"])
        finally:
            git("worktree", "remove", "--force", str(work), cwd=root)


def review_requests(root: Path) -> list[dict]:
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        raise ForkError("Conflict reviews require GITHUB_REPOSITORY and an authenticated gh CLI")
    pages = json.loads(run("gh", "api", "--paginate", "--slurp", f"repos/{repository}/pulls?state=all&per_page=100", cwd=root))
    reviews = []
    related = []
    metadata = {}
    for pr in (item for page in pages for item in page):
        if ((pr["head"].get("repo") or {}).get("full_name") != repository
                or not pr["head"]["ref"].startswith("fork-sync/resolve/")):
            continue
        related.append(pr)
        marker = re.search(r"<!-- fork-sync-request\r?\n(.*?)\r?\n-->", pr.get("body") or "", re.S)
        if not marker:
            continue
        request = json.loads(marker.group(1))
        if not isinstance(request, dict) or set(request) != {"fork", "upstream", "tag"} or not all(
            isinstance(request[key], str) and re.fullmatch(r"[0-9a-f]{40}", request[key]) for key in ("fork", "upstream")
        ) or (request["tag"] is not None and not isinstance(request["tag"], str)):
            raise ForkError("Invalid conflict review metadata")
        base, head = review_branches(request)
        if pr["base"]["ref"] != base or pr["head"]["ref"] != head:
            raise ForkError("Conflict review metadata does not match its branches")
        metadata[(base, head)] = request
    for pr in related:
        request = metadata.get((pr["base"]["ref"], pr["head"]["ref"]))
        if not request:
            raise ForkError(f"Conflict review #{pr['number']} lost its request metadata")
        reviews.append({**pr, "request": request})
    return sorted(reviews, key=lambda pr: pr["number"])


def review_cleanup(root: Path, reviews: list[dict], source: str, promotions: list[tuple[str | None, str]]) -> dict[str, str]:
    """Return reviewed branch tips safe to delete atomically with their promotion."""
    selected = []
    for tag, candidate in promotions:
        upstream = git("rev-parse", candidate + "^", cwd=root)
        matching = [pr for pr in reviews if pr["request"] == {"fork": source, "upstream": upstream, "tag": tag}
                    and pr.get("merged_at") and pr.get("merge_commit_sha") and pr.get("head", {}).get("sha")]
        if matching:
            selected.append(max(matching, key=lambda pr: pr["number"]))
    if not selected:
        return {}
    current = review_requests(root)
    deletions = {}
    for pr in selected:
        request = pr["request"]
        related = [item for item in current if item["request"] == request]
        if any(item["state"] == "open" for item in related):
            continue
        latest = max((item for item in related if item.get("merged_at")), key=lambda item: item["number"], default=None)
        merged = pr.get("merge_commit_sha")
        reviewed_head = pr.get("head", {}).get("sha")
        if (not latest or latest["number"] != pr["number"] or not merged or not reviewed_head
                or latest.get("merge_commit_sha") != merged or latest.get("head", {}).get("sha") != reviewed_head):
            continue
        base, head = review_branches(request)
        expected = {f"refs/heads/{base}": merged, f"refs/heads/{head}": reviewed_head}
        remote = git("ls-remote", "--heads", "origin", *expected, cwd=root)
        actual = {line.split()[1]: line.split()[0] for line in remote.splitlines()}
        if any(expected[ref] != tip for ref, tip in actual.items()):
            continue
        if f"refs/heads/{head}" in actual:
            # A merged PR's head can receive more work before this run starts.
            git("fetch", "--no-tags", "origin", reviewed_head, cwd=root)
            ancestor = git("merge-base", reviewed_head, merged, cwd=root)
            if ancestor != reviewed_head and git("rev-parse", reviewed_head + "^{tree}", cwd=root) != git(
                "rev-parse", merged + "^{tree}", cwd=root
            ):
                continue
        deletions.update(actual)
    return deletions


def create_review(root: Path, cfg: dict, request: dict, conflicts: list[str]) -> str:
    base, head = review_branches(request)
    incoming = review_base(root, cfg, request)
    remote = git("ls-remote", "--heads", "origin", f"refs/heads/{base}", f"refs/heads/{head}", cwd=root)
    existing = {line.split()[1]: line.split()[0] for line in remote.splitlines()}
    expected = {f"refs/heads/{base}": incoming, f"refs/heads/{head}": request["fork"]}
    if existing and existing != expected:
        raise ForkError("Conflict review branches changed; refusing to overwrite resolution work")
    if not existing:
        git("push", "--atomic", f"--force-with-lease=refs/heads/{base}:", f"--force-with-lease=refs/heads/{head}:",
            "origin", f"{incoming}:refs/heads/{base}", f"{request['fork']}:refs/heads/{head}", cwd=root)
    target = request["tag"] or "upstream main"
    body = (
        f"Replay the fork onto {target} (`{request['upstream']}`).\n\n"
        "Resolve conflicts using GitHub's Resolve conflicts button or local Git, then merge this PR into its temporary base branch. "
        "Do not change the base to main. The next sync validates the reviewed merge, regenerates bundles, and promotes one commit "
        "directly above the exact upstream revision. This target is not promoted until validation succeeds.\n\n"
        "Conflicting files:\n" + "\n".join(f"- `{path}`" for path in conflicts) +
        f"\n\n<!-- fork-sync-request\n{json.dumps(request, sort_keys=True)}\n-->\n"
    )
    return run("gh", "pr", "create", "--repo", os.environ["GITHUB_REPOSITORY"], "--base", base, "--head", head,
               "--title", f"Resolve upstream conflicts: {target}", "--body-file", "-", cwd=root, data=body.encode()).decode().strip()


def replay_or_review(root: Path, cfg: dict, source: str, upstream: str, *, tag: str | None = None,
                     push: bool, reviews: list[dict]) -> tuple[str | None, dict | None]:
    source = git("rev-parse", source, cwd=root)
    # Open work blocks promotion; otherwise the newest reviewed repair supersedes older merges.
    ordered = sorted(reviews, key=lambda pr: (pr.get("state") != "open", not bool(pr.get("merged_at")), -pr.get("number", 0)))
    for pr in ordered:
        request = pr["request"]
        if request["fork"] != source or request["tag"] != tag:
            continue
        if request["upstream"] != upstream:
            if tag:
                raise ForkError("Upstream tag changed since conflict review was opened")
            if pr["state"] == "closed" and not pr["merged_at"]:
                continue
        if pr["merged_at"]:
            merged = pr["merge_commit_sha"]
            git("fetch", "--no-tags", "origin", merged, cwd=root)
            expected_base = review_base(root, cfg, request)
            run("git", "merge-base", "--is-ancestor", expected_base, merged, cwd=root)
            return replay(root, cfg, source, request["upstream"], tag=tag, resolved=merged), None
        return None, {**request, "url": pr["html_url"], "state": "cancelled" if pr["state"] == "closed" else "open"}
    try:
        return replay(root, cfg, source, upstream, tag=tag), None
    except ReplayConflict as error:
        request = {"fork": source, "upstream": upstream, "tag": tag}
        url = create_review(root, cfg, request, error.conflicts) if push else None
        print(f"Conflict resolution pending: {url or ', '.join(error.conflicts)}", file=sys.stderr)
        return None, {**request, "url": url, "state": "open" if push else "conflict"}


def verify_archive(archive: Path, details: dict) -> str:
    with tarfile.open(archive, "r:gz") as bundle:
        names = bundle.getnames()
        package_file = bundle.extractfile("package/package.json")
        if package_file is None:
            raise ForkError("Archive has no package manifest")
        manifest = json.load(package_file)
        if manifest["name"] != details["name"] or manifest["version"] != details["version"]:
            raise ForkError("Archive name/version mismatch")
        required = ["package/" + manifest["main"].removeprefix("./")]
        if manifest.get("types"):
            required.append("package/" + manifest["types"].removeprefix("./"))
        for host in ("pi", "openclaw"):
            for entry in manifest.get(host, {}).get("extensions", []):
                required.append("package/" + entry.removeprefix("./"))

        def export_targets(value):
            if isinstance(value, str):
                return ["package/" + value.removeprefix("./")]
            if isinstance(value, dict):
                return [target for item in value.values() for target in export_targets(item)]
            if isinstance(value, list):
                return [target for item in value for target in export_targets(item)]
            return []

        required.extend(export_targets(manifest.get("exports")))
        if any(not any(fnmatch.fnmatchcase(name, target) for name in names) for target in required):
            raise ForkError("Archive is missing a declared entry point")
        for member in bundle.getmembers():
            if not member.isfile():
                continue
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise ForkError("Unsafe archive path")
            if member.name.endswith((".js", ".mjs", ".d.ts")):
                content = bundle.extractfile(member).read().decode(errors="replace")
                if re.search(r"(?:from\s+|import\s*\()\s*['\"][^'\"]*agent-plugin-core", content):
                    raise ForkError("Archive imports monorepo sources")
    return "sha512-" + base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()


def registry_state(details: dict, integrity: str) -> str:
    url = "https://registry.npmjs.org/" + urllib.parse.quote(details["name"], safe="") + "/" + details["version"]
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            current = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            # Per-package workflow concurrency plus this check prevents an older
            # stable/prerelease run from moving the corresponding dist-tag backwards.
            index_url = "https://registry.npmjs.org/" + urllib.parse.quote(details["name"], safe="")
            try:
                with urllib.request.urlopen(index_url, timeout=30) as response:
                    latest = json.load(response).get("dist-tags", {}).get(details["dist_tag"])
            except urllib.error.HTTPError as missing:
                if missing.code != 404:
                    raise
                latest = None
            if latest and semver(latest) > semver(details["version"]):
                return "missing-historical"
            return "missing"
        raise
    if current.get("dist", {}).get("integrity") != integrity:
        raise ForkError("Published npm version has different archive bytes; version is immutable")
    return "matching"


def preflight_assets(root: Path, details: dict, archive: Path) -> None:
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        raise ForkError("Asset preflight requires GITHUB_REPOSITORY")
    result = subprocess.run(
        ["gh", "api", f"repos/{repository}/releases/tags/{urllib.parse.quote(details['tag'], safe='')}"],
        cwd=root, capture_output=True, check=False,
    )
    if result.returncode:
        try:
            missing = str(json.loads(result.stdout).get("status")) == "404"
        except (ValueError, TypeError):
            missing = False
        if missing:
            return
        raise ForkError("Unable to validate existing GitHub release assets before publishing")
    metadata = {key: value for key, value in details.items() if key != "registry"}
    expected = {archive.name: archive.read_bytes(), "source.json": (json.dumps(metadata, indent=2) + "\n").encode()}
    for asset in json.loads(result.stdout)["assets"]:
        if asset["name"] in expected:
            actual = run("gh", "api", "-H", "Accept: application/octet-stream", asset["url"], cwd=root)
            if actual != expected[asset["name"]]:
                raise ForkError("Immutable release asset differs; refusing npm publication")


def synchronize(root: Path, cfg: dict, *, push: bool) -> dict:
    if push:
        compatibility_tools()
    if git("status", "--porcelain", "--untracked-files=no", cwd=root):
        raise ForkError("Synchronization requires a clean tracked checkout")
    head = git("rev-parse", "HEAD", cwd=root)
    tags = fetch_upstream(root, cfg)
    upstream = git("rev-parse", "refs/remotes/upstream/main", cwd=root)
    old_main = git("ls-remote", "origin", "refs/heads/main", cwd=root).split()[0]
    if old_main != head:
        raise ForkError("Concurrent main update; refresh checkout and retry")
    reviews = review_requests(root) if push else []
    existing = refs(root, "refs/tags/")
    publish = []
    for tag in existing:
        try:
            _, package, version, _ = release_package(tag, cfg)
        except ForkError:
            continue
        # This durable parent check detects moved upstream tags in fresh CI clones too.
        details = validate_release(root, cfg, tag, f"refs/tags/{tag}")
        if "-selfhosted." in version or semver(version) >= semver(package["floor"]):
            publish.append(details)
    plan = release_plan(cfg, tags, set(existing))
    planned_tags = {item["tag"] for item in plan}
    # Manual fix reviews also resume on the scheduled sync after their PR is merged.
    for pr in reviews:
        request = pr["request"]
        tag = request["tag"]
        if (request["fork"] != head or not tag or "-selfhosted." not in tag or tag in existing or tag in planned_tags
                or (pr["state"] == "closed" and not pr["merged_at"])):
            continue
        group, _, version, dist_tag = release_package(tag, cfg)
        base_tag = re.sub(r"-selfhosted\.[1-9]\d*$", "", tag)
        if tags.get(base_tag) != request["upstream"]:
            raise ForkError("Upstream tag changed since conflict review was opened")
        plan.append({"group": group, "tag": tag, "upstream": request["upstream"], "version": version, "dist_tag": dist_tag})
        planned_tags.add(tag)
    pending = []
    main = head
    if git("rev-parse", "HEAD^", cwd=root) != upstream:
        candidate, review = replay_or_review(root, cfg, head, upstream, push=push, reviews=reviews)
        main = candidate or head
        if review:
            pending.append(review)
    releases = []
    for item in plan:
        patched, review = replay_or_review(root, cfg, head, item["upstream"], tag=item["tag"], push=push, reviews=reviews)
        if review:
            pending.append(review)
        else:
            releases.append({**item, "patched": patched})
    for pr in reviews:
        request = pr["request"]
        if (pr["state"] == "open" and request["fork"] == head
                and not any(item.get("url") == pr["html_url"] for item in pending)):
            pending.append({**request, "url": pr["html_url"], "state": "open"})
    # Keep pending PRs tied to the same fork commit until review is complete.
    if any(item["state"] != "cancelled" for item in pending):
        main = head
    # Review branches may be unvalidated; production main/tags must all pass checks.
    cleanup = {}
    if push and (main != head or releases):
        check_release_targets(root, cfg, releases)
        promotions = ([(None, main)] if main != head else []) + [(item["tag"], item["patched"]) for item in releases]
        cleanup = review_cleanup(root, reviews, head, promotions)
        refspecs = [f"{main}:refs/heads/main"]
        for item in releases:
            # Empty expected value is a lease requiring the remote tag to be absent.
            refspecs.append(f"{item['patched']}:refs/tags/{item['tag']}")
        leases = [f"--force-with-lease=refs/heads/main:{old_main}"] + [
            f"--force-with-lease=refs/tags/{item['tag']}:" for item in releases]
        leases += [f"--force-with-lease={ref}:{tip}" for ref, tip in cleanup.items()]
        git("push", "--atomic", *leases, "origin", *refspecs, *(f":{ref}" for ref in cleanup), cwd=root)
    publish += [{**item, "source": item["patched"]} for item in releases]
    publish.sort(key=lambda item: (item["group"], semver(item["version"])))
    return {"main": main, "upstream": upstream, "releases": releases, "publish": publish, "pending": pending, "pushed": push,
            "deleted_review_branches": list(cleanup)}


def check_release_targets(root: Path, cfg: dict, releases: list[dict]) -> None:
    expected = {re.sub(r"-selfhosted\.[1-9]\d*$", "", item["tag"]): item["upstream"] for item in releases}
    if not expected:
        return
    patterns = [ref for tag in expected for ref in (f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")]
    advertised = git("ls-remote", "--tags", cfg["upstream"], *patterns, cwd=root)
    actual = {line.split()[1]: line.split()[0] for line in advertised.splitlines()}
    for tag, commit in expected.items():
        if actual.get(f"refs/tags/{tag}^{{}}", actual.get(f"refs/tags/{tag}")) != commit:
            raise ForkError(f"Upstream tag changed during validation: {tag}")


def dispatch_pending(root: Path, cfg: dict, plan: dict) -> list[str]:
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        raise ForkError("Dispatch requires GITHUB_REPOSITORY and an authenticated gh CLI")
    pages = json.loads(run("gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100", cwd=root))
    releases = {item["tag_name"]: item for page in pages for item in page}
    dispatched = []
    groups = set()
    for item in plan["publish"]:
        release = releases.get(item["tag"])
        if release and not release["draft"]:
            source_asset = next((asset for asset in release["assets"] if asset["name"] == "source.json"), None)
            if not source_asset:
                raise ForkError(f"Completed release {item['tag']} lacks source.json; inspect before retrying")
            source = json.loads(run("gh", "api", "-H", "Accept: application/octet-stream", source_asset["url"], cwd=root))
            if source.get("source") != item["source"]:
                raise ForkError(f"Immutable release source changed: {item['tag']}")
            continue
        if item["group"] in groups:
            continue
        package = cfg["packages"][item["group"]]
        # One oldest unfinished release per package per poll; later polls resume the queue.
        run("gh", "workflow", "run", package["workflow"], "--repo", repository,
            "--ref", f"refs/tags/{item['tag']}", "-f", f"tag={item['tag']}", cwd=root)
        dispatched.append(item["tag"])
        groups.add(item["group"])
    return dispatched


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prune").add_argument("--check", action="store_true")
    sub.add_parser("verify").add_argument("--install", action="store_true")
    sub.add_parser("sync").add_argument("--push", action="store_true")
    sub.add_parser("plan")
    sub.add_parser("dispatch").add_argument("plan", type=Path)
    release = sub.add_parser("release")
    release.add_argument("tag")
    release.add_argument("--archive", type=Path)
    release.add_argument("--registry", action="store_true")
    release.add_argument("--preflight", action="store_true")
    fix = sub.add_parser("fix")
    fix.add_argument("tag", help="Exact upstream-tag-selfhosted.N")
    fix.add_argument("--push", action="store_true")
    args = parser.parse_args()
    cfg = config()
    if args.command == "prune":
        result = {"removed": prune(ROOT, cfg, check=args.check)}
    elif args.command == "verify":
        verify(ROOT, install=args.install)
        result = {"verified": True}
    elif args.command == "plan":
        result = release_plan(cfg, fetch_upstream(ROOT, cfg), set(refs(ROOT, "refs/tags/")))
    elif args.command == "sync":
        result = synchronize(ROOT, cfg, push=args.push)
    elif args.command == "dispatch":
        result = {"dispatched": dispatch_pending(ROOT, cfg, json.loads(args.plan.read_text()))}
    elif args.command == "fix":
        if args.push:
            compatibility_tools()
        if not re.search(r"-selfhosted\.[1-9]\d*$", args.tag):
            raise ForkError("Manual fixes require an upstream-tag-selfhosted.N tag")
        base_tag = re.sub(r"-selfhosted\.[1-9]\d*$", "", args.tag)
        tags = fetch_upstream(ROOT, cfg)
        if base_tag not in tags:
            raise ForkError("Unknown upstream tag")
        existing = args.tag in refs(ROOT, "refs/tags/")
        reviews = []
        cleanup = {}
        if existing:
            patched = validate_release(ROOT, cfg, args.tag, f"refs/tags/{args.tag}")["source"]
        else:
            reviews = review_requests(ROOT) if args.push else []
            patched, pending = replay_or_review(ROOT, cfg, "HEAD", tags[base_tag], tag=args.tag, push=args.push,
                                               reviews=reviews)
            if pending:
                print(json.dumps({"tag": args.tag, "pending": pending, "pushed": False}, indent=2))
                return 0
        if args.push and not existing:
            check_release_targets(ROOT, cfg, [{"tag": args.tag, "upstream": tags[base_tag]}])
            head = git("rev-parse", "HEAD", cwd=ROOT)
            cleanup = review_cleanup(ROOT, reviews, head, [(args.tag, patched)])
            git("push", "--atomic", f"--force-with-lease=refs/heads/main:{head}", f"--force-with-lease=refs/tags/{args.tag}:",
                *(f"--force-with-lease={ref}:{tip}" for ref, tip in cleanup.items()),
                "origin", f"{head}:refs/heads/main", f"{patched}:refs/tags/{args.tag}", *(f":{ref}" for ref in cleanup), cwd=ROOT)
        result = {"tag": args.tag, "patched": patched, "pushed": args.push, "reused": existing,
                  "deleted_review_branches": list(cleanup)}
    else:
        result = validate_release(ROOT, cfg, args.tag)
        if args.archive:
            result["integrity"] = verify_archive(args.archive, result)
            if args.registry:
                result["registry"] = registry_state(result, result["integrity"])
            if args.preflight:
                preflight_assets(ROOT, result, args.archive)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ForkError, OSError, ValueError) as error:
        print(f"Fork operation stopped: {error}", file=sys.stderr)
        raise SystemExit(1)
