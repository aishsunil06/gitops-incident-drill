"""The git side of the drill: commits are the deploy mechanism."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


class DesiredState:
    """A working copy of the repository Argo CD tracks.

    Every change the GitOps arm makes goes through here, so a deploy and a
    rollback are the same operation -- a commit -- and can be timed the same
    way.
    """

    def __init__(self, repo_url: str, workdir: Path):
        self.repo_url = repo_url
        self.workdir = workdir

    def clone(self) -> None:
        if self.workdir.exists():
            subprocess.run(["rm", "-rf", str(self.workdir)], check=True)
        self.workdir.parent.mkdir(parents=True, exist_ok=True)
        self._run("git", "clone", "-q", self.repo_url, str(self.workdir), cwd=self.workdir.parent)
        self._git("config", "user.name", "Aishwarya Sunil")
        self._git("config", "user.email", "aishsunil06@gmail.com")
        # The bare repo on the server has its default HEAD, which need not be
        # the branch Argo CD tracks, so a plain clone can land with no working
        # tree at all. Check the tracked branch out explicitly.
        self._git("checkout", "-q", "-B", "main", "origin/main")

    def _git(self, *args: str) -> str:
        return self._run("git", *args, cwd=self.workdir)

    @staticmethod
    def _run(*args: str, cwd: Path) -> str:
        r = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(args)} failed: {r.stderr.strip()}")
        return r.stdout.strip()

    @property
    def values_path(self) -> Path:
        return self.workdir / "charts" / "checkout-api" / "values.yaml"

    def set_value(self, key: str, value: str) -> None:
        """Rewrite one scalar in values.yaml.

        Line-oriented on purpose: a YAML round-trip would reformat the file and
        make every commit in the drill look like a whole-file rewrite, which
        would make ``git revert`` test something other than what it tests in a
        real repository.
        """
        lines = self.values_path.read_text().splitlines()
        indent, want = ("", key)
        if "." in key:
            parent, want = key.split(".", 1)
            indent = "  "
            # find the parent block first
            start = next(i for i, l in enumerate(lines) if l.startswith(f"{parent}:"))
        else:
            start = 0
        for i in range(start, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith(f"{want}:") and lines[i].startswith(indent):
                prefix = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                lines[i] = f'{prefix}{want}: "{value}"'
                self.values_path.write_text("\n".join(lines) + "\n")
                return
        raise KeyError(f"{key} not found in {self.values_path}")

    def commit_push(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        sha = self._git("rev-parse", "HEAD")
        self._git("push", "-q", "origin", "HEAD:main")
        return sha

    def revert_push(self, sha: str, message: str) -> str:
        """The GitOps rollback: a new commit that undoes a known-bad one.

        Not a force-push back to the old revision. Reverting forward is what
        teams actually do, and it costs an extra reconcile the force-push
        would not, which is part of what is being measured.
        """
        self._git("revert", "--no-edit", "-n", sha)
        self._git("commit", "-q", "-m", message)
        new = self._git("rev-parse", "HEAD")
        self._git("push", "-q", "origin", "HEAD:main")
        return new

    def head(self) -> str:
        return self._git("rev-parse", "HEAD")
