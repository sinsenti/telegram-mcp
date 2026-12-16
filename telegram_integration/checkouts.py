"""Read-only local Git identity. Never inherit another checkout from the listener."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .contracts import Blocked


@dataclass(frozen=True)
class VerifiedDestination:
    """Canonical project identity and the precise checkout bound to a chat."""

    project_id: str
    cwd: str
    project_root: str | None = None
    checkout: dict | None = None

    @classmethod
    def from_record(cls, record):
        return cls(record['project_id'], record['cwd'], record.get('project_root'), record.get('checkout'))

    def as_record(self):
        record = dict(project_id=self.project_id, cwd=self.cwd)
        if self.checkout is not None:
            record.update(project_root=self.project_root, checkout=self.checkout)
        return record

    @property
    def root(self):
        return self.project_root or self.cwd

    def validate_catalog(self, projects):
        roots = [project.roots for project in projects if project.id == self.project_id]
        if roots != [(Path(self.root),)] or not Path(self.cwd).is_dir():
            raise Blocked('Saved project or working directory changed before start')
        if self.checkout and any(
            Path(self.cwd) == root.resolve()
            for project in projects
            if project.id != self.project_id
            for root in project.roots
        ):
            raise Blocked('Another project owns this checkout')


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    try:
        return subprocess.run(
            ['git', '-C', root, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=5,
            text=True,
        ).stdout.removesuffix('\n')
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise Blocked('Cannot verify local Git checkout') from exc


def common_dir(path):
    root = Path(path).resolve(strict=True)
    for parent in (root, *root.parents):
        try:
            (parent / '.git').lstat()
        except FileNotFoundError:
            continue
        return str(
            Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
        )


def checkout(project, branch):
    """Select a registered branch by exact name, never a caller-provided path."""
    root = Path(project['cwd'])
    if not branch or not isinstance(branch, str) or root.resolve(strict=True) != root:
        raise Blocked('Expected an exact project root and worktree branch')
    if git(root, 'rev-parse', '--show-toplevel') != str(root):
        raise Blocked('Project is not a Git top-level directory')
    records = git(root, 'worktree', 'list', '--porcelain', '-z').split('\0\0')
    matches = []
    for record in records:
        fields = record.split('\0')
        if 'branch refs/heads/' + branch in fields and not any(x.startswith('prunable') for x in fields):
            matches.append(Path(fields[0].removeprefix('worktree ')))
    if len(matches) != 1:
        raise Blocked('Expected exactly one registered worktree for this branch')
    path = matches[0]
    common = common_dir(root)
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or path == root
        or git(path, 'rev-parse', '--show-toplevel') != str(path)
        or not common
        or common_dir(path) != common
        or git(path, 'symbolic-ref', 'HEAD') != 'refs/heads/' + branch
        or git(path, 'rev-parse', '--absolute-git-dir') == git(root, 'rev-parse', '--absolute-git-dir')
    ):
        raise Blocked('Worktree does not belong to this project')
    identity = path.stat()
    return VerifiedDestination(
        project_id=project['project_id'],
        project_root=str(root),
        cwd=str(path),
        checkout=dict(branch=branch, common=common, device=identity.st_dev, inode=identity.st_ino),
    ).as_record()
