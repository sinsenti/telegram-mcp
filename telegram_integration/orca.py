"""Orca checkout without agent launch, with independent Git verification."""

import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from .checkouts import checkout, git
from .contracts import Blocked


def registered_paths(root):
    records = git(root, 'worktree', 'list', '--porcelain', '-z').split('\0')
    return {entry.removeprefix('worktree ') for entry in records if entry.startswith('worktree ')}


@dataclass(frozen=True)
class CheckoutPlan:
    project: dict
    branch: str
    base: str
    commit: str

    @property
    def root(self):
        return Path(self.project['cwd'])

    @classmethod
    def inspect(cls, project, branch):
        root = Path(project['cwd'])
        if root.resolve() != root or git(root, 'rev-parse', '--show-toplevel') != str(root):
            raise Blocked('The assigned project must be a Git root.')
        if git(root, 'for-each-ref', '--format=%(refname)', 'refs/heads/' + branch):
            raise Blocked('This branch already exists. Choose a new name.')
        base = git(root, 'symbolic-ref', '--short', 'HEAD')
        commit = git(root, 'rev-parse', '--verify', 'HEAD')
        return cls(project, branch, base, commit)


@dataclass(frozen=True)
class OrcaCheckout:
    executable: str
    plan: CheckoutPlan
    before: set[str]

    @classmethod
    def prepare(cls, plan):
        executable = shutil.which(os.environ.get('ORCA_CLI_COMMAND') or 'orca-ide')
        if not executable:
            raise Blocked('Orca unavailable')
        if CheckoutPlan.inspect(plan.project, plan.branch) != plan:
            raise Blocked('Base changed before checkout')
        return cls(executable, plan, registered_paths(plan.root))

    async def create(self):
        process = await asyncio.create_subprocess_exec(
            self.executable,
            'worktree',
            'create',
            '--repo',
            'path:' + str(self.plan.root),
            '--name',
            self.plan.branch,
            '--environment',
            'local',
            '--branch',
            self.plan.branch,
            '--base-branch',
            self.plan.commit,
            '--setup',
            'skip',
            '--no-parent',
            '--json',
            cwd=self.plan.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                k: v
                for k, v in os.environ.items()
                if not k.startswith('GIT_') and k not in ('ORCA_ENVIRONMENT', 'ORCA_PAIRING_CODE')
            },
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 60)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        response = json.loads(stdout)
        if (
            process.returncode
            or response.get('error')
            or response.get('ok') is False
            or not (response.get('ok') is True or response.get('result'))
        ):
            raise Blocked('Unconfirmed Orca result')
        return await asyncio.to_thread(self._verified_checkout)

    def _verified_checkout(self):
        route = checkout(self.plan.project, self.plan.branch)
        if registered_paths(self.plan.root) - self.before != {route['cwd']}:
            raise Blocked('Ambiguous worktree creation')
        if git(route['cwd'], 'rev-parse', 'HEAD') != self.plan.commit:
            raise Blocked('Worktree base changed')
        return route
