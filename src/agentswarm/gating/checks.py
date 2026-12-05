"""Hard checks: deterministic commands run in the sandbox on an artifact's files (proposal §11.2, step 1)."""

import io
import shutil
import tarfile
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Protocol

from pydantic import BaseModel, ConfigDict

from agentswarm.core.config import CheckConfig, TutorialTarget
from agentswarm.core.domain import ArtifactContext, FindingKind, Level
from agentswarm.gating.harness import TestHarness
from agentswarm.gating.ratchet import Outcomes, Progress, UnusableTestRun
from agentswarm.gating.samples import MarkdownBlocks, TutorialReport, TutorialRun
from agentswarm.workspace.git import Commit, Git, GitError
from agentswarm.workspace.sandbox import Sandbox, Sandboxes, SandboxResult


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CheckStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"  # it ran and found a problem
    ERROR = "error"  # it couldn't run properly: a timeout, a missing tool, a crash of the runner itself

    @classmethod
    def of(cls, result: SandboxResult, failure_exit_codes: tuple[int, ...] | None) -> "CheckStatus":
        if result.exit_code == 0:
            return cls.PASSED
        if result.exit_code is None:
            return cls.ERROR
        if failure_exit_codes is None or result.exit_code in failure_exit_codes:
            return cls.FAILED
        return cls.ERROR


class CheckResult(Frozen):
    name: str
    status: CheckStatus
    output: str  # the tail of stdout and stderr
    done: bool = (
        False  # the check's goal is met with nothing left to do (a progress ratchet with no failing test)
    )

    @property
    def passed(self) -> bool:
        return self.status is CheckStatus.PASSED

    @property
    def failed(self) -> bool:
        """It ran and found a problem: evidence. An error running it is not."""
        return self.status is CheckStatus.FAILED


class HardCheck(Protocol):
    """A deterministic check run in a directory holding the artifact's files."""

    @property
    def name(self) -> str: ...

    @property
    def kind(self) -> FindingKind: ...

    def run(self, cwd: Path) -> CheckResult: ...


class CommandCheck:
    """A hard check that runs a command in a sandbox; exit code 0 passes."""

    OUTPUT_LIMIT = 4000  # characters of output kept, from the end, for the finding

    def __init__(self, name: str, config: CheckConfig, sandbox: Sandbox) -> None:
        self._name = name
        self._config = config
        self._sandbox = sandbox

    @property
    def name(self) -> str:
        return self._name

    @property
    def kind(self) -> FindingKind:
        return self._config.kind

    @property
    def command(self) -> tuple[str, ...]:
        return self._config.command

    def run(self, cwd: Path) -> CheckResult:
        return self.run_on(cwd, ())

    def run_on(
        self, cwd: Path, paths: Sequence[str], failure_exit_codes: tuple[int, ...] | None = None
    ) -> CheckResult:
        """Run the check's command on specific paths (appended as arguments), e.g. one test file.

        `failure_exit_codes` overrides the check's own, e.g. to count a test that can't import yet as failing.
        """
        result = self._sandbox.run((*self._config.command, *paths), cwd, self._config.timeout_s)
        if result.timed_out:  # once more: a slow start (a cold Docker container) is no verdict on the work
            result = self._sandbox.run((*self._config.command, *paths), cwd, self._config.timeout_s)
        codes = failure_exit_codes if failure_exit_codes is not None else self._config.failure_exit_codes
        status = CheckStatus.of(result, codes)
        return CheckResult(name=self._name, status=status, output=result.output[-self.OUTPUT_LIMIT :])


class CheckSet:
    """Builds the configured hard checks by name, all running in the project's sandbox."""

    def __init__(self, configs: dict[str, CheckConfig], sandbox: Sandbox) -> None:
        self._configs = configs
        self._sandbox = sandbox

    def build(self, names: Sequence[str]) -> list[HardCheck]:
        return [self.check(name) for name in names]

    def check(self, name: str) -> HardCheck:
        """The named check: a ratchet when its configuration names a level, else a plain command."""
        config = self._configs[name]
        if config.tutorial is not None:
            return TutorialCheck(name, config.tutorial)
        if config.ratchet is not None:
            return RatchetCheck(name, config, config.ratchet, self._sandbox)
        return self.command(name)

    def command(self, name: str) -> CommandCheck:
        return CommandCheck(name, self._configs[name], self._sandbox)


class Parts:
    """The steps of a split are building blocks. A step that doesn't complete its task (its last step, at
    every level of splitting) can't be expected to make a test pass on its own, so a progress ratchet asks
    of it only that it break nothing (2026-10-11: a CommonMark item split three levels deep failed its first
    tiny step on every model, for want of a newly passing test, though nothing broke)."""

    @staticmethod
    def checks(checks: Sequence["HardCheck"], ctx: ArtifactContext) -> tuple["HardCheck", ...]:
        if ctx.completes:
            return tuple(checks)
        return tuple(c.without_progress() if isinstance(c, RatchetCheck) else c for c in checks)


class RatchetCheck:
    """A hard check that passes when the work moves the level's test suite forward without breaking any test.

    `cwd` must be a git worktree of the project, as executors' and gates' checkouts are: the level it is
    compared with is the merge base of its HEAD and the level's branch.
    """

    FLAGS: ClassVar[tuple[str, ...]] = ("-rA", "--tb=no")
    why: str = ""  # why the last run measured nothing

    def __init__(
        self, name: str, config: CheckConfig, level: Level, sandbox: Sandbox, git: Git | None = None
    ):
        self._name = name
        self._config = config
        self._level = level
        self._sandbox = sandbox
        self._git = git or Git()
        self._known: dict[str, Outcomes] = {}  # the level's outcomes, per commit

    @property
    def protected(self) -> tuple[str, ...]:
        """Path prefixes of the tests held to the ratchet; empty: every test is."""
        return self._config.protected

    def without_progress(self) -> "RatchetCheck":
        """The same check judging a refactor: breaking nothing is enough (it shares the level's outcomes)."""
        if not self._config.progress:
            return self
        lenient = RatchetCheck(
            self._name,
            self._config.model_copy(update={"progress": False}),
            self._level,
            self._sandbox,
            self._git,
        )
        lenient._known = self._known
        return lenient

    @property
    def name(self) -> str:
        return self._name

    @property
    def kind(self) -> FindingKind:
        return self._config.kind

    def run(self, cwd: Path) -> CheckResult:
        try:
            base = self._git.run(cwd, "merge-base", "HEAD", self._level)
        except GitError as error:
            return CheckResult(name=self._name, status=CheckStatus.ERROR, output=f"no merge base: {error}")
        before = self.outcomes_at(cwd, base)
        if before is None:
            return CheckResult(
                name=self._name, status=CheckStatus.ERROR, output=f"the tests don't run on {base}: {self.why}"
            )
        now = self.outcomes(cwd, base)
        if now is None:
            return CheckResult(
                name=self._name,
                status=CheckStatus.ERROR,
                output=f"the tests gave no usable result: {self.why}",
            )
        progress = Progress(base=before, now=now, protected=self._config.protected)
        wanted = self._config.progress
        status = CheckStatus.PASSED if progress.acceptable(wanted) else CheckStatus.FAILED
        output = progress.summary(self._level, base, progress=wanted)
        done = wanted and progress.nothing_left and status is CheckStatus.PASSED
        return CheckResult(name=self._name, status=status, output=output, done=done)

    def outcomes(self, cwd: Path, base: str | None = None) -> Outcomes | None:
        """The suite's outcomes in `cwd`; None when the run measured nothing (it timed out, the runner failed,
        or no test outcome came out), with the reason in `why`."""
        trusted = self.conftests(cwd, base) if base is not None else None
        with TestHarness(self._config.protected, trusted).copy(cwd) as guarded:
            return self.measured(guarded)

    def conftests(self, cwd: Path, commit: str) -> dict[str, str]:
        """The conftest.py files at `commit`, by path: the ones the producer didn't write."""
        names = self._git.run(cwd, "ls-tree", "-r", "--name-only", commit).splitlines()
        return {
            n: self._git.attempt(cwd, "show", f"{commit}:{n}").stdout
            for n in names
            if n == "conftest.py" or n.endswith("/conftest.py")
        }

    def measured(self, guarded: Path) -> Outcomes | None:
        """The suite's outcomes in a tree the harness has already guarded."""
        result = self._sandbox.run((*self._config.command, *self.FLAGS), guarded, self._config.timeout_s)
        try:
            return Outcomes.of(result)
        except UnusableTestRun as error:
            self.why = str(error)
            return None

    def outcomes_at(self, cwd: Path, commit: str) -> Outcomes | None:
        """The suite's outcomes on a plain copy of `commit`, next to `cwd` (so the sandbox can mount it)."""
        if commit in self._known:
            return self._known[commit]
        copy = cwd.parent / f"_ratchet-{commit[:12]}"
        shutil.rmtree(copy, ignore_errors=True)
        copy.mkdir(parents=True)
        try:
            archive = self._git.archive(cwd, commit)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(copy, filter="data")
            TestHarness(self._config.protected).guard(copy)
            found = self.measured(copy)
        finally:
            shutil.rmtree(copy, ignore_errors=True)
        if found is not None:
            self._known[commit] = found
        return found


class TutorialCheck:
    """The hard check of a tutorial written as a document project: its sections' code blocks, in reading
    order, run against the repository it is about. It is a ratchet: a change passes when no fewer blocks
    pass than on the level it is compared with, so a revision can't break what ran, and every fix moves the
    run past the block that stopped it. A writer's change that fails it gets the report: which block failed,
    in which section file, with the error. It never reports `done`: blocks that all pass say nothing about
    whether a writer's section is written, and `done` would let the writer skip its task."""

    def __init__(
        self, name: str, target: TutorialTarget, run: TutorialRun | None = None, git: Git | None = None
    ) -> None:
        self._name = name
        self._target = target
        self._run = run or TutorialRun(Sandboxes.build(target.sandbox), target.timeout_s)
        self._git = git or Git()
        self._known: dict[str, TutorialReport] = {}  # the level's report, per commit

    @property
    def name(self) -> str:
        return self._name

    @property
    def kind(self) -> FindingKind:
        return FindingKind.TEST_FAILURE

    def report(self, cwd: Path) -> TutorialReport:
        """The sections in `cwd`, run."""
        folder = cwd / self._target.sections
        files = (
            sorted(p for p in folder.glob("*.md") if not p.name.startswith(".")) if folder.is_dir() else []
        )
        return self.run_files([(f"{self._target.sections}/{p.name}", p.read_text()) for p in files])

    def report_at(self, cwd: Path, commit: str) -> TutorialReport:
        """The sections as they are at `commit` of the project, run once per commit."""
        if commit not in self._known:
            at = Commit(cwd, commit, self._git)
            folder = f"{self._target.sections}/"
            files = [
                f
                for f in at.files()
                if f.startswith(folder)
                and f.endswith(".md")
                and "/" not in f.removeprefix(folder)
                and not f.removeprefix(folder).startswith(".")
            ]
            self._known[commit] = self.run_files([(f, at.read(f)) for f in files])
        return self._known[commit]

    def run_files(self, files: Sequence[tuple[str, str]]) -> TutorialReport:
        blocks = MarkdownBlocks.document(files)
        return self._run.run_blocks(blocks, "the document", self._target.repository, self._target.commit)

    def run(self, cwd: Path) -> CheckResult:
        try:
            base = self._git.run(cwd, "merge-base", "HEAD", self._target.level)
        except GitError as error:
            return CheckResult(name=self._name, status=CheckStatus.ERROR, output=f"no merge base: {error}")
        before = self.report_at(cwd, base)
        now = self.report(cwd)
        if now.timed_out and not before.timed_out:
            return CheckResult(name=self._name, status=CheckStatus.ERROR, output=f"timed out\n{now.render()}")
        kept = now.passing >= before.passing
        summary = (
            f"{now.passing} of {now.runnable} runnable blocks pass, against {before.passing} on "
            f"{self._target.level}: "
            + ("none lost" if kept else "fewer than before, so the change is refused")
        )
        return CheckResult(
            name=self._name,
            status=CheckStatus.PASSED if kept else CheckStatus.FAILED,
            output=f"{summary}\n{now.render()}"[-CommandCheck.OUTPUT_LIMIT :],
        )
