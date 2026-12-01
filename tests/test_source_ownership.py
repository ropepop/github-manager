from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from github_manager.github import GitHubClient, ensure_git_commit
from github_manager.models import GitHubRepo
from github_manager.runner import RunOptions, run_manager
from github_manager.sanitizer import inspect_source, prepare_project
from github_manager.scanner import scan_projects
from github_manager.syncer import sync_private_project, sync_staged_project


class SourceOwnershipTests(unittest.TestCase):
    def test_shared_and_retired_sources_cannot_be_discovered_saved_or_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            workspace = root / "manager"
            remotes = root / "remotes"
            remotes.mkdir()
            sources = []
            repos = []
            environment = {"HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull,
                           "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file"}
            with patch.dict(os.environ, environment):
                for number, (relative, identity) in enumerate([
                    ("Documents/ops", "physical-ops"),
                    ("Documents/pixel-phone", "physical-pixel"),
                    ("ops-recovery/2026-10-03/pixel-phone-canonical", "recovery"),
                    ("Documents/renamed-ops", "ops"),
                    ("Documents/renamed-pixel", "pixel-phone-canonical"),
                    ("Documents/authenticated-ops", "ops"),
                    ("Documents/ssh-pixel", "pixel-phone-canonical"),
                    ("Documents/push-only", "push-source"),
                ]):
                    source = home / relative
                    bare = remotes / f"source-{number}.git"
                    repo = _seed(source, bare, "ropepop", identity)
                    if source.name == "authenticated-ops":
                        _git(source, "remote", "set-url", "origin", "https://placeholder@github.com/ropepop/ops.git")
                    if source.name == "ssh-pixel":
                        _git(source, "remote", "set-url", "origin", "ssh://git@github.com/ropepop/pixel-phone-canonical.git")
                    if source.name == "push-only":
                        _git(source, "remote", "set-url", "--push", "origin", "https://github.com/ropepop/ops.git")
                    repos.append(repo)
                    (source / "private-note.txt").write_text("PRIVATE_SENTINEL\n")
                    (source / "README.md").write_text("unfinished intended work\n")
                    (source / "staged.txt").write_text("unrelated staged work\n")
                    _git(source, "add", "staged.txt")
                    nested = source / "public-child"
                    nested_bare = remotes / f"child-{number}.git"
                    repos.append(_seed(nested, nested_bare, "ropepop", "public-child", private=False))
                    sources.append((source, bare, repo, _state(source), _git(bare, "rev-parse", "main")))

                alias = home / "Documents" / "legacy-alias"
                alias.symlink_to(sources[0][0], target_is_directory=True)
                public_bare = remotes / "public-ops.git"
                public_repo = _seed(root / "public-seed", public_bare, "ropepop", "public-ops", private=False)
                repos.append(public_repo)
                public_head = _git(public_bare, "rev-parse", "main")
                ordinary = home / "Documents" / "ordinary"
                ordinary_bare = remotes / "ordinary.git"
                ordinary_repo = _seed(ordinary, ordinary_bare, "other-owner", "ops")
                (ordinary / "README.md").write_text("ordinary change\n")
                repos.append(ordinary_repo)
                retained_stage = workspace / "staging" / "blocked" / "README.md"
                retained_stage.parent.mkdir(parents=True)
                retained_stage.write_text("existing public copy\n")

                with patch("github_manager.runner.GitHubClient") as client:
                    client.return_value.list_repos.return_value = repos
                    results, _ = run_manager(RunOptions(
                        documents_root=home, workspace=workspace, owner="ropepop",
                        sanitized_counterparts=True, public_only=True,
                        drop_blocked_files=True, refresh_readme=False, interactive=False,
                    ))
                    client.return_value.create_public_repo_from_path.assert_not_called()
                    client.return_value.ensure_private_repo.assert_not_called()

                self.assertEqual([result.candidate.path for result in results], [ordinary])
                self.assertEqual([candidate.path for candidate in scan_projects(
                    home, collapse_nested=False, respect_git_roots=False,
                )], [ordinary])
                self.assertEqual(_git(public_bare, "rev-parse", "main"), public_head)
                self.assertEqual(list(workspace.rglob("private-note.txt")), [])
                for source, bare, repo, state, remote_head in sources:
                    with self.subTest(source=source.name):
                        self.assertEqual(_state(source), state)
                        self.assertEqual(_git(bare, "rev-parse", "main"), remote_head)
                        self.assertEqual(scan_projects(source), [])
                        targets = [source, source / "public-child"]
                        if source == sources[0][0]:
                            targets.append(alias)
                        for target in targets:
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                prepare_project(target, workspace / "staging", "blocked", refresh_readme_file=False)
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                inspect_source(target)
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                sync_private_project(repo, target)
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                sync_staged_project(public_repo, target, workspace)
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                ensure_git_commit(target, "must not save shared work")
                            with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                                GitHubClient("ropepop").create_public_repo_from_path("unused", target)
                        self.assertEqual(_state(source), state)
                        self.assertEqual(_git(bare, "rev-parse", "main"), remote_head)

                self.assertEqual(retained_stage.read_text(), "existing public copy\n")
                self.assertEqual(_git(public_bare, "rev-parse", "main"), public_head)

                for identity in ("ops", "pixel-phone-canonical"):
                    protected_target = GitHubRepo(owner="ropepop", name=identity, url=str(ordinary_bare), is_private=True)
                    with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                        sync_private_project(protected_target, ordinary)
                    with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                        sync_staged_project(protected_target, ordinary, workspace)
                    with self.assertRaisesRegex(RuntimeError, "shared Ops workflow"):
                        GitHubClient("ropepop").create_public_repo_from_path(identity, ordinary)
                sync_private_project(ordinary_repo, ordinary)
                self.assertEqual(_git(ordinary_bare, "rev-parse", "main"), _git(ordinary, "rev-parse", "HEAD"))
                self.assertEqual(_git(ordinary_bare, "show", "main:README.md"), "ordinary change\n")


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(path), *args], text=True, capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout


def _seed(source: Path, bare: Path, owner: str, name: str, private: bool = True) -> GitHubRepo:
    source.mkdir(parents=True)
    _git(bare.parent, "init", "--bare", str(bare))
    _git(source, "init", "-b", "main")
    (source / "README.md").write_text("original\n")
    (source / "pyproject.toml").write_text(f'[project]\nname = "{source.name}"\n')
    (source / ".gitignore").write_text("private-note.txt\npublic-child/\n")
    _git(source, "add", "-A")
    _git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "seed")
    _git(source, "push", str(bare), "HEAD:main")
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    url = f"https://github.com/{owner}/{name}.git" if private else str(bare)
    _git(source, "remote", "add", "origin", url)
    _git(source, "remote", "set-url", "--push", "origin", str(bare))
    return GitHubRepo(owner=owner, name=name, url=url, is_private=private)


def _state(source: Path) -> tuple[str, str, str]:
    return (_git(source, "rev-parse", "HEAD"), _git(source, "ls-files", "--stage"),
            _git(source, "status", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
