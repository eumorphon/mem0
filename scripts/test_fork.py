"""Exercise replay safety with disposable local repositories; never contact GitHub."""
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fork  # noqa: E402


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repository"
    root.mkdir()
    fork.git("init", "-b", "main", cwd=root)
    fork.git("config", "user.name", "Fixture", cwd=root)
    fork.git("config", "user.email", "fixture@example.invalid", cwd=root)
    cfg = {"keep": ["kept.txt", "fork.json", "package.json"], "packages": {}}
    (root / "kept.txt").write_text("upstream\n")
    (root / "discarded.txt").write_text("not retained\n")
    (root / "fork.json").write_text(json.dumps(cfg))
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "upstream baseline", cwd=root)
    base = fork.git("rev-parse", "HEAD", cwd=root)
    (root / "kept.txt").write_text("fork customization\n")
    fork.prune(root, cfg)
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "feat: integration fork", cwd=root)
    head = fork.git("rev-parse", "HEAD", cwd=root)
    return root, cfg, base, head


def test_unrelated_upstream_changes_are_pruned_and_parent_is_exact(repository):
    root, cfg, base, head = repository
    fork.git("checkout", "--detach", base, cwd=root)
    (root / "new-unrelated.txt").write_text("new SDK source\n")
    (root / "discarded.txt").write_text("changed SDK source\n")
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "upstream update", cwd=root)
    upstream = fork.git("rev-parse", "HEAD", cwd=root)
    patched = fork.replay(root, cfg, head, upstream, validate=False)
    assert fork.git("rev-parse", patched + "^", cwd=root) == upstream
    assert fork.git("rev-list", "--count", f"{upstream}..{patched}", cwd=root) == "1"
    assert fork.git("show", patched + ":kept.txt", cwd=root) == "fork customization"
    assert set(fork.git("ls-tree", "-r", "--name-only", patched, cwd=root).splitlines()) == {"fork.json", "kept.txt"}
    assert fork.replay(root, cfg, head, upstream, validate=False) == patched


def test_retained_conflict_stops_without_changing_refs(repository):
    root, cfg, base, head = repository
    fork.git("checkout", "--detach", base, cwd=root)
    (root / "kept.txt").write_text("conflicting upstream change\n")
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "upstream conflict", cwd=root)
    upstream = fork.git("rev-parse", "HEAD", cwd=root)
    before = fork.git("show-ref", cwd=root)
    with pytest.raises(fork.ReplayConflict, match="cherry-pick"):
        fork.replay(root, cfg, head, upstream, validate=False)
    assert fork.git("show-ref", cwd=root) == before
    assert fork.git("rev-parse", "HEAD", cwd=root) == upstream
    assert len(fork.git("worktree", "list", "--porcelain", cwd=root).split("worktree ")) == 2


@pytest.fixture
def conflicting_repository(repository):
    root, cfg, base, head = repository
    fork.git("checkout", "--detach", base, cwd=root)
    (root / "kept.txt").write_text("upstream conflicting text\n")
    (root / "discarded.txt").write_text("SDK changes must not require conflict resolution\n")
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "upstream update", cwd=root)
    upstream = fork.git("rev-parse", "HEAD", cwd=root)
    return root, cfg, base, head, upstream


def test_conflicts_are_native_git_pr_conflicts_without_preselected_content(conflicting_repository):
    root, cfg, base, head, upstream = conflicting_repository
    request = {"fork": head, "upstream": upstream, "tag": None}
    incoming = fork.review_base(root, cfg, request)
    assert fork.git("rev-parse", incoming + "^", cwd=root) == base
    assert fork.git("rev-parse", incoming + "^2", cwd=root) == upstream
    assert fork.git("show", incoming + ":kept.txt", cwd=root) == "upstream conflicting text"
    assert "discarded.txt" not in fork.git("ls-tree", "-r", "--name-only", incoming, cwd=root).splitlines()
    result = fork.subprocess.run(["git", "merge-tree", "--write-tree", head, incoming], cwd=root, capture_output=True)
    assert result.returncode == 1
    assert "kept.txt" in result.stdout.decode()
    assert "discarded.txt" not in result.stdout.decode()


def test_older_release_also_produces_native_conflicts(conflicting_repository):
    root, cfg, older, head, newer = conflicting_repository
    # Rebase the fork's tree onto the newer upstream, then replay toward its ancestor.
    head = fork.snapshot(root, fork.git("rev-parse", head + "^{tree}", cwd=root), newer, head, "feat: fork\n")
    incoming = fork.review_base(root, cfg, {"fork": head, "upstream": older, "tag": "fixture-v1.0.0"})
    assert fork.git("rev-parse", incoming + "^", cwd=root) == newer
    result = fork.subprocess.run(["git", "merge-tree", "--write-tree", head, incoming], cwd=root, capture_output=True)
    assert result.returncode == 1
    assert "kept.txt" in result.stdout.decode()


def test_upstream_delete_conflict_also_requests_review(repository):
    root, cfg, base, head = repository
    fork.git("checkout", "--detach", base, cwd=root)
    fork.git("rm", "kept.txt", cwd=root)
    fork.git("commit", "-m", "upstream deleted retained file", cwd=root)
    upstream = fork.git("rev-parse", "HEAD", cwd=root)
    with pytest.raises(fork.ReplayConflict) as result:
        fork.replay(root, cfg, head, upstream, validate=False)
    assert result.value.conflicts == ["kept.txt"]


def test_reviewed_merge_is_flattened_to_exact_upstream_parent(conflicting_repository, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    incoming = fork.review_base(root, cfg, {"fork": head, "upstream": upstream, "tag": None})
    # GitHub's editor merges the PR base into its head before the final PR merge.
    fork.git("checkout", "--detach", head, cwd=root)
    with pytest.raises(fork.ForkError, match="git merge"):
        fork.git("merge", "--no-commit", incoming, cwd=root)
    (root / "kept.txt").write_text("human-reviewed combination\n")
    (root / "package.json").write_text(json.dumps({"name": "@eumorphon/fixture", "version": "1.0.0"}))
    reviewed_cfg = {**cfg, "keep": [*cfg["keep"], "reviewed.txt"]}
    (root / "reviewed.txt").write_text("Added deliberately during review\n")
    (root / "fork.json").write_text(json.dumps(reviewed_cfg))
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "Resolve upstream conflicts", cwd=root)
    resolved_head = fork.git("rev-parse", "HEAD", cwd=root)
    fork.git("checkout", "--detach", incoming, cwd=root)
    fork.git("merge", "--no-ff", "-m", "Merge reviewed PR", resolved_head, cwd=root)
    reviewed = fork.git("rev-parse", "HEAD", cwd=root)
    before = fork.git("show-ref", cwd=root)
    patched = fork.replay(root, cfg, head, upstream, resolved=reviewed, validate=False)
    assert fork.git("rev-parse", patched + "^", cwd=root) == upstream
    assert fork.git("rev-list", "--count", upstream + ".." + patched, cwd=root) == "1"
    assert fork.git("show", patched + ":kept.txt", cwd=root) == "human-reviewed combination"
    assert fork.git("show", patched + ":reviewed.txt", cwd=root) == "Added deliberately during review"
    assert fork.git("show-ref", cwd=root) == before
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "name": "@eumorphon/fixture", "directory": "."}}
    tagged = fork.replay(root, cfg, head, upstream, tag="fixture-v1.0.0-selfhosted.1", resolved=reviewed, validate=False)
    assert json.loads(fork.git("show", tagged + ":package.json", cwd=root))["version"] == "1.0.0-selfhosted.1"
    monkeypatch.setattr(fork, "verify", lambda *args, **kwargs: (_ for _ in ()).throw(fork.ForkError("validation failed")))
    with pytest.raises(fork.ForkError, match="validation failed"):
        fork.replay(root, cfg, head, upstream, resolved=reviewed)
    assert fork.git("show-ref", cwd=root) == before


@pytest.mark.parametrize("state", ["open", "closed"])
def test_pending_review_is_reused_without_overwriting_branches(conflicting_repository, monkeypatch, state):
    root, cfg, _, head, upstream = conflicting_repository
    request = {"fork": head, "upstream": upstream, "tag": None}
    pr = {"request": request, "state": state, "merged_at": None, "html_url": "https://github.example/pr/1"}
    monkeypatch.setattr(fork, "replay", lambda *args, **kwargs: pytest.fail("Existing resolution must not be restarted"))
    # A later upstream commit must not replace a pending main resolution.
    reviews = [pr]
    if state == "open":
        reviews.insert(0, {"request": request, "state": "closed", "merged_at": "2026-11-28", "number": 0})
    result, pending = fork.replay_or_review(root, cfg, head, "f" * 40 if state == "open" else upstream, push=True, reviews=reviews)
    assert result is None
    assert pending["upstream"] == upstream
    assert pending["state"] == ("open" if state == "open" else "cancelled")


def test_dry_run_reports_conflict_without_remote_writes(conflicting_repository, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    monkeypatch.setattr(fork, "create_review", lambda *args: pytest.fail("Dry run must not create a PR"))
    before = fork.git("show-ref", cwd=root)
    result, pending = fork.replay_or_review(root, cfg, head, upstream, push=False, reviews=[])
    assert result is None and pending["state"] == "conflict" and pending["url"] is None
    assert fork.git("show-ref", cwd=root) == before


def test_stale_review_does_not_override_current_fork(conflicting_repository, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    pr = {"request": {"fork": "f" * 40, "upstream": upstream, "tag": None}}
    monkeypatch.setattr(fork, "replay", lambda *args, **kwargs: "new-candidate")
    assert fork.replay_or_review(root, cfg, head, upstream, push=False, reviews=[pr]) == ("new-candidate", None)


def test_review_of_moved_release_tag_stops(conflicting_repository):
    root, cfg, _, head, upstream = conflicting_repository
    tag = "fixture-v1.0.0"
    pr = {"request": {"fork": head, "upstream": upstream, "tag": tag}, "state": "open", "merged_at": None}
    with pytest.raises(fork.ForkError, match="Upstream tag changed"):
        fork.replay_or_review(root, cfg, head, "f" * 40, tag=tag, push=False, reviews=[pr])


def test_review_branches_are_created_once_and_never_overwritten(conflicting_repository, tmp_path, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/repository")
    actual_run = fork.run
    calls = []

    def gh(*args, **kwargs):
        if args[:3] == ("gh", "pr", "create"):
            calls.append((args, kwargs["data"]))
            return b"https://github.example/pr/1\n"
        return actual_run(*args, **kwargs)

    monkeypatch.setattr(fork, "run", gh)
    request = {"fork": head, "upstream": upstream, "tag": None}
    assert fork.create_review(root, cfg, request, ["kept.txt"]) == "https://github.example/pr/1"
    base, resolve = fork.review_branches(request)
    assert fork.git("rev-parse", f"refs/heads/{resolve}", cwd=remote) == head
    fork.run("git", "merge-base", "--is-ancestor", upstream, f"refs/heads/{base}", cwd=remote)
    assert fork.git("rev-parse", "main", cwd=remote) == head
    assert b"fork-sync-request" in calls[0][1] and b"kept.txt" in calls[0][1]
    # A retry after the branch push but before successful PR creation can reuse untouched refs.
    fork.create_review(root, cfg, request, ["kept.txt"])
    fork.git("update-ref", f"refs/heads/{resolve}", fork.git("rev-parse", f"refs/heads/{base}", cwd=remote), cwd=remote)
    before = fork.git("show-ref", cwd=remote)
    with pytest.raises(fork.ForkError, match="refusing to overwrite"):
        fork.create_review(root, cfg, request, ["kept.txt"])
    assert fork.git("show-ref", cwd=remote) == before
    assert len(calls) == 2


def test_merged_pr_is_validated_and_unrelated_merge_is_rejected(conflicting_repository, tmp_path, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    request = {"fork": head, "upstream": upstream, "tag": None}
    incoming = fork.review_base(root, cfg, request)
    fork.git("checkout", "--detach", incoming, cwd=root)
    with pytest.raises(fork.ForkError):
        fork.git("merge", "--no-commit", head, cwd=root)
    (root / "kept.txt").write_text("reviewed merge\n")
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "Reviewed merge", cwd=root)
    merged = fork.git("rev-parse", "HEAD", cwd=root)
    fork.git("push", "origin", f"{merged}:refs/heads/reviewed", cwd=root)
    pr = {"request": request, "state": "closed", "merged_at": "2026-11-28", "merge_commit_sha": merged, "number": 1}
    validation = []
    monkeypatch.setattr(fork, "verify", lambda *args, **kwargs: validation.append(kwargs))
    actual_run = fork.run

    def hook(*args, **kwargs):
        if args[:2] == ("pre-commit", "run"):
            validation.append("hooks")
            return b""
        return actual_run(*args, **kwargs)

    monkeypatch.setattr(fork, "run", hook)
    patched, pending = fork.replay_or_review(root, cfg, head, upstream, push=True, reviews=[pr])
    assert pending is None
    assert fork.git("rev-parse", patched + "^", cwd=root) == upstream
    assert fork.git("show", patched + ":kept.txt", cwd=root) == "reviewed merge"
    assert validation == [{"install": True}, "hooks"]
    assert fork.git("rev-parse", "main", cwd=remote) == head
    (root / "kept.txt").write_text("repaired reviewed result\n")
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "-m", "Repair failed validation", cwd=root)
    repaired = fork.git("rev-parse", "HEAD", cwd=root)
    fork.git("push", "origin", f"{repaired}:refs/heads/reviewed", cwd=root)
    followup = {**pr, "number": 2, "merge_commit_sha": repaired}
    patched, pending = fork.replay_or_review(root, cfg, head, upstream, push=True, reviews=[pr, followup])
    assert fork.git("show", patched + ":kept.txt", cwd=root) == "repaired reviewed result"
    assert pending is None
    pr["merge_commit_sha"] = head
    with pytest.raises(fork.ForkError, match="merge-base"):
        fork.replay_or_review(root, cfg, head, upstream, push=True, reviews=[pr])
    assert validation == [{"install": True}, "hooks"] * 2


def test_review_metadata_is_bound_to_same_repository_and_branch_names(repository, monkeypatch):
    root, _, base, head = repository
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/repository")
    request = {"fork": head, "upstream": base, "tag": None}
    incoming, resolve = fork.review_branches(request)
    pr = {"number": 1, "head": {"ref": resolve, "repo": {"full_name": "fixture/repository"}},
          "base": {"ref": incoming}, "body": '<!-- fork-sync-request\n' + json.dumps(request) + '\n-->'}
    monkeypatch.setattr(fork, "run", lambda *args, **kwargs: json.dumps([[pr]]).encode())
    assert fork.review_requests(root)[0]["request"] == request
    followup = {**pr, "number": 2, "body": "Repair validation failure using the same review branches."}
    monkeypatch.setattr(fork, "run", lambda *args, **kwargs: json.dumps([[pr, followup]]).encode())
    assert len(fork.review_requests(root)) == 2
    monkeypatch.setattr(fork, "run", lambda *args, **kwargs: json.dumps([[pr]]).encode())
    pr["head"]["repo"]["full_name"] = "attacker/repository"
    assert fork.review_requests(root) == []
    pr["head"]["repo"]["full_name"] = "fixture/repository"
    pr["base"]["ref"] = "main"
    with pytest.raises(fork.ForkError, match="does not match its branches"):
        fork.review_requests(root)


def test_sync_keeps_main_and_tags_unchanged_while_pr_is_open(conflicting_repository, tmp_path, monkeypatch):
    root, cfg, _, head, upstream = conflicting_repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    fork.git("checkout", "--detach", head, cwd=root)
    fork.git("update-ref", "refs/remotes/upstream/main", upstream, cwd=root)
    pr = {"request": {"fork": head, "upstream": upstream, "tag": None}, "state": "open",
          "merged_at": None, "html_url": "https://github.example/pr/1"}
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {})
    before = fork.git("show-ref", cwd=remote)
    plan = fork.synchronize(root, cfg, push=True)
    assert plan["main"] == head
    assert plan["pending"][0]["url"] == pr["html_url"]
    assert plan["releases"] == [] and plan["publish"] == []
    assert fork.git("show-ref", cwd=remote) == before


def test_scheduled_sync_resumes_manual_fix_reviews(repository, tmp_path, monkeypatch):
    root, cfg, base, head = repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    fork.git("update-ref", "refs/remotes/upstream/main", base, cwd=root)
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "name": "@eumorphon/fixture", "directory": ".", "floor": "1.0.0"}}
    tag = "fixture-v1.0.0-selfhosted.1"
    pr = {"request": {"fork": head, "upstream": base, "tag": tag}, "state": "closed", "merged_at": "2026-11-28"}
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": base})
    monkeypatch.setattr(fork, "release_plan", lambda *args: [])
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)
    seen = []

    def reviewed(*args, **kwargs):
        seen.append(kwargs["tag"])
        return head, None  # validated candidate with the correct upstream parent

    monkeypatch.setattr(fork, "replay_or_review", reviewed)
    result = fork.synchronize(root, cfg, push=True)
    assert seen == [tag]
    assert result["pending"] == []
    assert fork.git("rev-parse", f"refs/tags/{tag}", cwd=remote) == head
    assert fork.git("rev-parse", "main", cwd=remote) == head


def test_manual_fix_returns_pending_without_creating_release_tag(conflicting_repository, monkeypatch, capsys):
    root, cfg, _, head, upstream = conflicting_repository
    fork.git("checkout", "--detach", head, cwd=root)
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "name": "@eumorphon/fixture", "directory": "."}}
    tag = "fixture-v1.0.0-selfhosted.1"
    pr = {"request": {"fork": head, "upstream": upstream, "tag": tag}, "state": "open",
          "merged_at": None, "html_url": "https://github.example/pr/1"}
    monkeypatch.setattr(fork, "ROOT", root)
    monkeypatch.setattr(fork, "config", lambda *args: cfg)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": upstream})
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(sys, "argv", ["fork.py", "fix", tag, "--push"])
    before = fork.git("show-ref", cwd=root)
    assert fork.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pending"]["url"] == pr["html_url"] and result["pushed"] is False
    assert fork.git("show-ref", cwd=root) == before


@pytest.fixture
def reviewed_promotion(repository, tmp_path):
    def prepare(tag=None):
        root, cfg, base, head = repository
        remote = tmp_path / "origin.git"
        if not remote.exists():
            fork.git("init", "--bare", str(remote), cwd=root)
            fork.git("remote", "add", "origin", str(remote), cwd=root)
        tree = fork.git("rev-parse", head + "^{tree}", cwd=root)
        upstream = fork.snapshot(root, base + "^{tree}", base, head, "Upstream update\n")
        request = {"fork": head, "upstream": upstream, "tag": tag}
        incoming = fork.review_base(root, cfg, request)
        merged = fork.git("commit-tree", tree, "-p", incoming, "-p", head, data=b"Reviewed merge\n", cwd=root)
        candidate = fork.git("commit-tree", tree, "-p", upstream, data=b"Validated fork\n", cwd=root)
        base_branch, head_branch = fork.review_branches(request)
        branches = {f"refs/heads/{base_branch}": merged, f"refs/heads/{head_branch}": head}
        fork.git("push", "origin", "main", *(f"{tip}:{ref}" for ref, tip in branches.items()), cwd=root)
        fork.git("update-ref", "refs/remotes/upstream/main", upstream, cwd=root)
        pr = {"request": request, "state": "closed", "merged_at": "2026-11-29", "number": 1,
              "merge_commit_sha": merged, "head": {"sha": head}}
        return root, cfg, head, upstream, candidate, pr, remote, branches

    return prepare


@pytest.mark.parametrize("mode", ["main", "scheduled-release", "manual-release"])
@pytest.mark.parametrize("head_deleted", [False, True])
def test_promotion_atomically_removes_review_branches(reviewed_promotion, monkeypatch, capsys, mode, head_deleted):
    tag = None if mode == "main" else "fixture-v1.0.0-selfhosted.1"
    root, cfg, head, upstream, candidate, pr, remote, branches = reviewed_promotion(tag)
    if head_deleted:
        fork.git("update-ref", "-d", list(branches)[1], cwd=remote)
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": upstream} if tag else {})
    monkeypatch.setattr(fork, "release_plan", lambda *args: [])
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)
    monkeypatch.setattr(fork, "replay_or_review", lambda *args, **kwargs: (candidate, None))
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "floor": "1.0.0"}}
    if mode == "manual-release":
        monkeypatch.setattr(fork, "ROOT", root)
        monkeypatch.setattr(fork, "config", lambda *args: cfg)
        monkeypatch.setattr(sys, "argv", ["fork.py", "fix", tag, "--push"])
        assert fork.main() == 0
        result = json.loads(capsys.readouterr().out)
    else:
        result = fork.synchronize(root, cfg, push=True)
    assert set(result["deleted_review_branches"]) == set(list(branches)[:1] if head_deleted else branches)
    assert not fork.git("ls-remote", "--heads", "origin", *branches, cwd=root)
    assert fork.git("rev-parse", "main", cwd=remote) == (head if mode == "manual-release" else candidate)
    if tag:
        assert fork.git("rev-parse", f"refs/tags/{tag}", cwd=remote) == candidate


@pytest.mark.parametrize("change", ["open-followup", "merged-repair", "head-tip", "base-tip", "unmerged-head", "squash-merge"])
def test_cleanup_preserves_unpromoted_resolution_work(reviewed_promotion, monkeypatch, change):
    root, _, head, upstream, candidate, pr, remote, branches = reviewed_promotion()
    fresh = [pr]
    if change == "open-followup":
        fresh += [{**pr, "state": "open", "merged_at": None, "number": 2}]
    elif change == "merged-repair":
        fresh += [{**pr, "number": 2}]
    elif change in ("head-tip", "base-tip"):
        ref = list(branches)[change == "head-tip"]
        fork.git("update-ref", ref, upstream, cwd=remote)
    else:
        tree = fork.git("rev-parse", (head if change == "squash-merge" else upstream) + "^{tree}", cwd=root)
        new_head = fork.git("commit-tree", tree, "-p", head, data=b"Head work\n", cwd=root)
        fork.git("push", "origin", f"{new_head}:{list(branches)[1]}", cwd=root)
        pr = {**pr, "head": {"sha": new_head}}
        fresh = [pr]
    monkeypatch.setattr(fork, "review_requests", lambda *args: fresh)
    before = fork.git("show-ref", cwd=remote)
    cleanup = fork.review_cleanup(root, [pr], head, [(None, candidate)])
    assert cleanup == (dict(zip(branches, [pr["merge_commit_sha"], new_head])) if change == "squash-merge" else {})
    assert fork.git("show-ref", cwd=remote) == before


@pytest.mark.parametrize("manual,failure", [(manual, failure) for manual in (False, True)
                                          for failure in ("validation", "concurrent-head", "concurrent-base")]
                         + [(True, "concurrent-tag")])
def test_failed_promotion_preserves_review_branches(reviewed_promotion, monkeypatch, manual, failure):
    tag = "fixture-v1.0.0-selfhosted.1" if manual else None
    root, cfg, head, upstream, candidate, pr, remote, branches = reviewed_promotion(tag)
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": upstream} if manual else {})
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)
    if manual:
        monkeypatch.setattr(fork, "ROOT", root)
        monkeypatch.setattr(fork, "config", lambda *args: cfg)
        monkeypatch.setattr(sys, "argv", ["fork.py", "fix", tag, "--push"])

    def validated(*args, **kwargs):
        if failure == "validation":
            raise fork.ForkError("Validation failed")
        return candidate, None

    monkeypatch.setattr(fork, "replay_or_review", validated)
    actual_git = fork.git
    expected = fork.refs(remote, "refs/")

    def race_before_push(*args, **kwargs):
        if args and args[0] == "push":
            target = f"refs/tags/{tag}" if failure == "concurrent-tag" else list(branches)[failure == "concurrent-head"]
            actual_git("update-ref", target, upstream, cwd=remote)
            expected.update(fork.refs(remote, "refs/"))
        return actual_git(*args, **kwargs)

    monkeypatch.setattr(fork, "git", race_before_push)
    with pytest.raises(fork.ForkError, match="Validation failed|git push"):
        fork.main() if manual else fork.synchronize(root, cfg, push=True)
    assert fork.refs(remote, "refs/") == expected
    assert fork.git("rev-parse", "main", cwd=remote) == head


def test_multiple_promotions_clean_only_unchanged_review_pairs(reviewed_promotion, monkeypatch):
    root, cfg, _, upstream, candidate, main_pr, remote, main_branches = reviewed_promotion()
    tag1, tag2 = "fixture-v1.0.0-selfhosted.1", "fixture-v1.0.0-selfhosted.2"
    *_, pr1, _, branches1 = reviewed_promotion(tag1)
    *_, pr2, _, branches2 = reviewed_promotion(tag2)
    fork.git("update-ref", list(branches1)[1], upstream, cwd=remote)
    monkeypatch.setattr(fork, "review_requests", lambda *args: [main_pr, pr1, pr2])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": upstream})
    monkeypatch.setattr(fork, "release_plan", lambda *args: [])
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)
    monkeypatch.setattr(fork, "replay_or_review", lambda *args, **kwargs: (candidate, None))
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "floor": "1.0.0"}}
    result = fork.synchronize(root, cfg, push=True)
    assert set(result["deleted_review_branches"]) == set(main_branches) | set(branches2)
    assert fork.git("rev-parse", "main", cwd=remote) == candidate
    for tag in (tag1, tag2):
        assert fork.git("rev-parse", f"refs/tags/{tag}", cwd=remote) == candidate
    assert fork.git("rev-parse", list(branches1)[0], cwd=remote) == pr1["merge_commit_sha"]
    assert fork.git("rev-parse", list(branches1)[1], cwd=remote) == upstream


def test_recreated_head_after_cleanup_check_is_not_deleted(reviewed_promotion, monkeypatch):
    root, cfg, _, upstream, candidate, pr, remote, branches = reviewed_promotion()
    head_ref = list(branches)[1]
    fork.git("update-ref", "-d", head_ref, cwd=remote)
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {})
    monkeypatch.setattr(fork, "replay_or_review", lambda *args, **kwargs: (candidate, None))
    actual_git = fork.git

    def recreate_before_push(*args, **kwargs):
        if args and args[0] == "push":
            actual_git("update-ref", head_ref, upstream, cwd=remote)
        return actual_git(*args, **kwargs)

    monkeypatch.setattr(fork, "git", recreate_before_push)
    result = fork.synchronize(root, cfg, push=True)
    assert result["deleted_review_branches"] == list(branches)[:1]
    assert fork.git("rev-parse", head_ref, cwd=remote) == upstream
    assert fork.git("rev-parse", "main", cwd=remote) == candidate


def test_pending_release_blocks_its_tag_and_main_but_allows_clean_release(repository, tmp_path, monkeypatch):
    root, cfg, base, head = repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    upstream = fork.snapshot(root, fork.git("rev-parse", base + "^{tree}", cwd=root), base, head, "upstream next\n")
    fork.git("update-ref", "refs/remotes/upstream/main", upstream, cwd=root)
    candidate = fork.snapshot(root, fork.git("rev-parse", head + "^{tree}", cwd=root), upstream, head, "fork next\n")
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "floor": "1.0.0"}}
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"fixture-v1.0.0": base, "fixture-v1.0.1": base})
    monkeypatch.setattr(fork, "review_requests", lambda *args: [])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)

    def prepare(*args, tag=None, **kwargs):
        if tag == "fixture-v1.0.0":
            return None, {"fork": head, "upstream": base, "tag": tag, "state": "open", "url": "review/1"}
        return (candidate if tag is None else head), None

    monkeypatch.setattr(fork, "replay_or_review", prepare)
    result = fork.synchronize(root, cfg, push=True)
    assert fork.git("rev-parse", "main", cwd=remote) == head
    assert "fixture-v1.0.0" not in fork.refs(remote, "refs/tags/")
    assert fork.git("rev-parse", "refs/tags/fixture-v1.0.1", cwd=remote) == head
    assert [item["tag"] for item in result["publish"]] == ["fixture-v1.0.1"]


def test_other_open_reviews_still_pause_main(repository, tmp_path, monkeypatch):
    root, cfg, base, head = repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    upstream = fork.snapshot(root, fork.git("rev-parse", base + "^{tree}", cwd=root), base, head, "upstream next\n")
    candidate = fork.snapshot(root, fork.git("rev-parse", head + "^{tree}", cwd=root), upstream, head, "fork next\n")
    fork.git("update-ref", "refs/remotes/upstream/main", upstream, cwd=root)
    pr = {"request": {"fork": head, "upstream": base, "tag": None}, "state": "open", "html_url": "review/other"}
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {})
    monkeypatch.setattr(fork, "review_requests", lambda *args: [pr])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)
    monkeypatch.setattr(fork, "replay_or_review", lambda *args, **kwargs: (candidate, None))
    result = fork.synchronize(root, cfg, push=True)
    assert result["main"] == head and result["pending"][0]["url"] == "review/other"
    assert fork.git("rev-parse", "main", cwd=remote) == head


def test_upstream_tag_moved_during_validation_prevents_production_push(repository, tmp_path, monkeypatch):
    root, cfg, base, head = repository
    remote = tmp_path / "origin.git"
    upstream = tmp_path / "upstream.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    fork.git("clone", "--bare", str(root), str(upstream), cwd=root)
    tag = "fixture-v1.0.0"
    fork.git("update-ref", f"refs/tags/{tag}", base, cwd=upstream)
    fork.git("update-ref", "refs/remotes/upstream/main", base, cwd=root)
    cfg["upstream"] = str(upstream)
    cfg["packages"] = {"fixture": {"prefix": "fixture-v", "floor": "1.0.0"}}
    fork.check_release_targets(root, cfg, [{"tag": tag, "upstream": base}])
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {tag: base})
    monkeypatch.setattr(fork, "review_requests", lambda *args: [])
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture",) * 4)

    def validation_race(*args, **kwargs):
        fork.git("update-ref", f"refs/tags/{tag}", head, cwd=upstream)
        return head, None

    monkeypatch.setattr(fork, "replay_or_review", validation_race)
    before = fork.git("show-ref", cwd=remote)
    with pytest.raises(fork.ForkError, match="Upstream tag changed during validation"):
        fork.synchronize(root, cfg, push=True)
    assert fork.git("show-ref", cwd=remote) == before


def test_conflict_artifacts_do_not_overwrite_other_requests(conflicting_repository):
    root, cfg, _, head, upstream = conflicting_repository
    for tag in ("fixture-v1.0.0", "fixture-v1.0.0-selfhosted.1"):
        with pytest.raises(fork.ReplayConflict):
            fork.replay(root, cfg, head, upstream, tag=tag, validate=False)
    reports = list((root / ".fork-artifacts").glob("replay-*.json"))
    assert len(reports) == 2
    assert {json.loads(path.read_text())["tag"] for path in reports} == {"fixture-v1.0.0", "fixture-v1.0.0-selfhosted.1"}


def test_failed_validation_never_moves_refs(repository, monkeypatch):
    root, cfg, base, head = repository
    before = fork.git("show-ref", cwd=root)
    monkeypatch.setattr(fork, "verify", lambda *args, **kwargs: (_ for _ in ()).throw(fork.ForkError("validation failed")))
    with pytest.raises(fork.ForkError, match="validation failed"):
        fork.replay(root, cfg, head, base)
    assert fork.git("show-ref", cwd=root) == before


def test_prune_keeps_untracked_tooling_and_checks_retained_boundary(repository):
    root, cfg, _, _ = repository
    local = root / "_bmad"
    local.mkdir()
    (local / "tool.py").write_text("local tooling")
    (root / "extra.txt").write_text("unretained")
    fork.git("add", "extra.txt", cwd=root)
    with pytest.raises(fork.ForkError, match="Unretained"):
        fork.prune(root, cfg, check=True)
    assert fork.prune(root, cfg) == ["extra.txt"]
    assert (local / "tool.py").is_file()
    fork.prune(root, cfg, check=True)


def package_config():
    return {"packages": {"opencode": {"name": "@eumorphon/opencode-plugin", "prefix": "opencode-v", "floor": "0.4.1"}}}


def test_release_plan_floor_prereleases_and_dist_tags():
    cfg = package_config()
    tags = {tag: "commit" for tag in ["v9.0.0", "opencode-v0.4.0", "opencode-v0.4.1", "opencode-v0.4.2-rc.1", "opencode-v0.4.2", "opencode-v0.4.2-selfhosted.1"]}
    plan = fork.release_plan(cfg, tags, {"opencode-v0.4.1"})
    assert [item["tag"] for item in plan] == ["opencode-v0.4.2-rc.1", "opencode-v0.4.2"]
    assert [item["dist_tag"] for item in plan] == ["rc", "latest"]
    assert fork.release_package("opencode-v0.4.1-selfhosted.1", cfg)[3] == "selfhosted"
    with pytest.raises(fork.ForkError):
        fork.release_package("opencode-v../../bad", cfg)


def test_scoped_archive_verification_and_immutable_registry(tmp_path, monkeypatch):
    details = {"name": "@eumorphon/plugin", "version": "1.2.3"}
    archive = tmp_path / "package.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, value in {"package/package.json": json.dumps({**details, "main": "dist/index.js"}), "package/dist/index.js": "export const plugin = 1;"}.items():
            content = value.encode()
            info = tarfile.TarInfo(name)
            info.size = len(content)
            bundle.addfile(info, io.BytesIO(content))
    integrity = fork.verify_archive(archive, details)
    assert integrity.startswith("sha512-")
    class Response(io.BytesIO):
        pass
    monkeypatch.setattr(fork.urllib.request, "urlopen", lambda *args, **kwargs: Response(json.dumps({"dist": {"integrity": integrity}}).encode()))
    assert fork.registry_state(details, integrity) == "matching"
    with pytest.raises(fork.ForkError, match="different archive bytes"):
        fork.registry_state(details, "different")
    with pytest.raises(fork.ForkError, match="name/version mismatch"):
        fork.verify_archive(archive, {**details, "version": "1.2.4"})


def test_existing_fork_tag_detects_upstream_movement_in_fresh_clone(repository):
    root, cfg, base, _ = repository
    cfg["packages"] = {"opencode": {"name": "@eumorphon/opencode-plugin", "directory": ".", "prefix": "opencode-v", "floor": "0.4.1"}}
    (root / "package.json").write_text(json.dumps({"name": "@eumorphon/opencode-plugin", "version": "0.4.1"}))
    fork.git("add", "package.json", cwd=root)
    fork.git("commit", "--amend", "--no-edit", cwd=root)
    fork.git("update-ref", "refs/remotes/upstream-tags/opencode-v0.4.1", base, cwd=root)
    fork.git("tag", "opencode-v0.4.1", cwd=root)
    assert fork.validate_release(root, cfg, "opencode-v0.4.1")["upstream"] == base
    # No prior fetched upstream ref is necessary: the fork tag's parent is durable evidence.
    fork.git("update-ref", "refs/remotes/upstream-tags/opencode-v0.4.1", "HEAD", cwd=root)
    with pytest.raises(fork.ForkError, match="exact upstream tag"):
        fork.validate_release(root, cfg, "opencode-v0.4.1", "refs/tags/opencode-v0.4.1")


def test_older_missing_version_uses_historical_channel(monkeypatch):
    details = {"name": "@eumorphon/plugin", "version": "1.2.3", "dist_tag": "latest"}

    def request(url, **kwargs):
        if url.endswith("/1.2.3"):
            raise fork.urllib.error.HTTPError(url, 404, "missing", {}, None)
        return io.BytesIO(json.dumps({"dist-tags": {"latest": "1.2.4"}}).encode())

    monkeypatch.setattr(fork.urllib.request, "urlopen", request)
    assert fork.registry_state(details, "sha512-fixture") == "missing-historical"
    assert details["dist_tag"] == "latest"  # logical release metadata stays deterministic


def test_poller_retries_drafts_and_dispatches_oldest_pending_per_package(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/repository")
    cfg = package_config()
    cfg["packages"]["opencode"]["workflow"] = "opencode-plugin-cd.yml"
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        if args[1] == "api":
            return json.dumps([[{"tag_name": "opencode-v0.4.1", "draft": True}]]).encode()
        return b""

    monkeypatch.setattr(fork, "run", command)
    items = [{"tag": "opencode-v" + version, "group": "opencode", "version": version, "source": "fork-sha"}
             for version in ("0.4.1", "0.4.2")]
    assert fork.dispatch_pending(tmp_path, cfg, {"publish": items}) == ["opencode-v0.4.1"]
    assert calls[-1][-1] == "tag=opencode-v0.4.1"
    assert "refs/tags/opencode-v0.4.1" in calls[-1]


def test_existing_selfhosted_floor_fix_is_reused_and_remains_retryable(repository, monkeypatch, capsys):
    root, cfg, base, _ = repository
    tag = "opencode-v0.4.1-selfhosted.1"
    cfg["packages"] = {"opencode": {"name": "@eumorphon/opencode-plugin", "directory": ".", "prefix": "opencode-v", "floor": "0.4.1"}}
    (root / "fork.json").write_text(json.dumps(cfg))
    (root / "package.json").write_text(json.dumps({"name": "@eumorphon/opencode-plugin", "version": "0.4.1-selfhosted.1"}))
    fork.git("add", "-A", cwd=root)
    fork.git("commit", "--amend", "--no-edit", cwd=root)
    head = fork.git("rev-parse", "HEAD", cwd=root)
    fork.git("tag", tag, cwd=root)
    fork.git("update-ref", "refs/remotes/upstream-tags/opencode-v0.4.1", base, cwd=root)
    fork.git("update-ref", "refs/remotes/upstream/main", base, cwd=root)
    original_git = fork.git

    def local_git(*args, **kwargs):
        if args[:2] == ("ls-remote", "origin"):
            return head + "\trefs/heads/main"
        return original_git(*args, **kwargs)

    monkeypatch.setattr(fork, "git", local_git)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {})
    plan = fork.synchronize(root, cfg, push=False)
    assert [item["tag"] for item in plan["publish"]] == [tag]
    monkeypatch.setattr(fork, "ROOT", root)
    monkeypatch.setattr(fork, "config", lambda *args: cfg)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {"opencode-v0.4.1": base})
    monkeypatch.setattr(sys, "argv", ["fork.py", "fix", tag])
    assert fork.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["reused"] is True
    assert result["patched"] == head


@pytest.mark.parametrize("version", ["1.2.3-01", "1.2.3-rc..1", "1.2.3+build..1"])
def test_invalid_semver_identifiers_are_rejected(version):
    with pytest.raises(fork.ForkError, match="Invalid semantic version"):
        fork.semver(version)


def test_numeric_prerelease_uses_installable_channel():
    assert fork.release_package("opencode-v1.2.3-1", package_config())[3] == "next"
    assert fork.release_package("opencode-v1.2.3+git-main", package_config())[3] == "latest"


def test_deleted_upstream_tag_stops_synchronization(repository, tmp_path):
    root, cfg, base, _ = repository
    upstream = tmp_path / "upstream.git"
    fork.git("clone", "--bare", str(root), str(upstream), cwd=root)
    cfg["upstream"] = str(upstream)
    fork.git("update-ref", "refs/tags/opencode-v1.0.0", base, cwd=upstream)
    assert fork.fetch_upstream(root, cfg)["opencode-v1.0.0"] == base
    fork.git("update-ref", "-d", "refs/tags/opencode-v1.0.0", cwd=upstream)
    with pytest.raises(fork.ForkError, match="Upstream tag changed"):
        fork.fetch_upstream(root, cfg)


@pytest.mark.parametrize("race", ["main", "tag"])
def test_atomic_push_rejects_competing_remote_refs_without_partial_updates(repository, tmp_path, monkeypatch, race):
    root, cfg, base, head = repository
    remote = tmp_path / "origin.git"
    fork.git("init", "--bare", str(remote), cwd=root)
    fork.git("remote", "add", "origin", str(remote), cwd=root)
    fork.git("push", "origin", "main", cwd=root)
    tree = fork.git("rev-parse", head + "^{tree}", cwd=root)
    upstream = fork.git("commit-tree", tree, "-p", base, data=b"upstream update\n", cwd=root)
    candidate = fork.git("commit-tree", tree, "-p", upstream, data=b"fork candidate\n", cwd=root)
    release = fork.git("commit-tree", tree, "-p", base, data=b"release candidate\n", cwd=root)
    tag = "opencode-v1.0.0"
    cfg["packages"] = {"opencode": {"prefix": "opencode-v", "floor": "1.0.0"}}
    fork.git("update-ref", "refs/remotes/upstream/main", upstream, cwd=root)
    monkeypatch.setattr(fork, "compatibility_tools", lambda: ("fixture", "fixture", "fixture"))
    monkeypatch.setattr(fork, "review_requests", lambda *args: [])
    monkeypatch.setattr(fork, "check_release_targets", lambda *args: None)
    monkeypatch.setattr(fork, "fetch_upstream", lambda *args: {tag: base})
    monkeypatch.setattr(fork, "replay", lambda *args, tag=None: release if tag else candidate)
    actual_git = fork.git
    expected = {}

    def race_before_push(*args, **kwargs):
        if args and args[0] == "push":
            target = "refs/heads/main" if race == "main" else f"refs/tags/{tag}"
            actual_git("update-ref", target, base, cwd=remote)
            expected.update(fork.refs(remote, "refs/"))
        return actual_git(*args, **kwargs)

    monkeypatch.setattr(fork, "git", race_before_push)
    with pytest.raises(fork.ForkError, match="git push"):
        fork.synchronize(root, cfg, push=True)
    assert fork.refs(remote, "refs/") == expected


def test_pack_verification_rejects_missing_archive_entry(tmp_path, monkeypatch):
    package = tmp_path / "plugin"
    package.mkdir()
    manifest = {"name": "@eumorphon/fixture", "version": "1.0.0", "main": "dist/index.js"}
    (package / "package.json").write_text(json.dumps(manifest))
    cfg = {"packages": {"fixture": {"directory": "plugin"}}}

    def pack(*args, **kwargs):
        destination = Path(args[-1])
        with tarfile.open(destination / "fixture.tgz", "w:gz") as bundle:
            content = json.dumps(manifest).encode()
            info = tarfile.TarInfo("package/package.json")
            info.size = len(content)
            bundle.addfile(info, io.BytesIO(content))
        return b""

    monkeypatch.setattr(fork, "run", pack)
    with pytest.raises(fork.ForkError, match="missing a declared entry"):
        fork.pack_archives(tmp_path, cfg)


def test_conflicting_github_asset_is_rejected_before_publication(tmp_path, monkeypatch):
    archive = tmp_path / "fixture.tgz"
    archive.write_bytes(b"expected archive")
    details = {"tag": "fixture-v1.0.0", "registry": "missing", "source": "abc"}
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/repository")
    response = {"assets": [{"name": "fixture.tgz", "url": "fixture-asset"}]}
    monkeypatch.setattr(fork.subprocess, "run", lambda *args, **kwargs: fork.subprocess.CompletedProcess(
        args, 0, stdout=json.dumps(response).encode(), stderr=b""))
    monkeypatch.setattr(fork, "run", lambda *args, **kwargs: b"different archive")
    with pytest.raises(fork.ForkError, match="refusing npm publication"):
        fork.preflight_assets(tmp_path, details, archive)


def test_push_requires_compatibility_tooling(repository, monkeypatch):
    for name in ("FORK_PYTHON_310", "FORK_PYTHON_311", "FORK_NODE20_BIN", "FORK_NODE22_BIN"):
        monkeypatch.delenv(name, raising=False)
    root, cfg, _, _ = repository
    with pytest.raises(fork.ForkError, match="require compatibility tooling"):
        fork.synchronize(root, cfg, push=True)


def test_archive_requires_conditional_exports_even_when_main_exists(tmp_path):
    manifest = {"name": "@eumorphon/fixture", "version": "1.0.0", "main": "dist/index.js",
                "exports": {".": {"import": "./dist/missing.js"}}}
    archive = tmp_path / "fixture.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, content in {"package/package.json": json.dumps(manifest).encode(), "package/dist/index.js": b"export {};"}.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            bundle.addfile(entry, io.BytesIO(content))
    with pytest.raises(fork.ForkError, match="missing a declared entry"):
        fork.verify_archive(archive, manifest)
