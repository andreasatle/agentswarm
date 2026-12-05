import sys
from pathlib import Path

import pytest

from agentswarm.core.config import CheckConfig
from agentswarm.gating.checks import CheckStatus, CommandCheck, TutorialCheck
from agentswarm.gating.samples import TutorialRun
from agentswarm.workspace.git import Git
from agentswarm.workspace.sandbox import LocalSandbox, SandboxResult
from tests.support.tutorial import TutorialRepository


class TestCheckStatus:
    @pytest.mark.parametrize(
        ("exit_code", "codes", "status"),
        [
            (0, (1,), CheckStatus.PASSED),
            (1, (1,), CheckStatus.FAILED),
            (2, (1,), CheckStatus.ERROR),  # pytest: collection error or interrupted
            (2, None, CheckStatus.FAILED),  # no codes configured: every non-zero exit is a failure
            (None, None, CheckStatus.ERROR),  # timed out or couldn't start
        ],
    )
    def test_classifies_how_a_command_ended(
        self, exit_code: int | None, codes: tuple[int, ...] | None, status: CheckStatus
    ) -> None:
        assert CheckStatus.of(SandboxResult(exit_code=exit_code, output=""), codes) is status


class TestCommandCheck:
    def test_an_error_running_the_check_blocks_but_is_not_a_failure(self, tmp_path: Path) -> None:
        config = CheckConfig(
            command=(sys.executable, "-c", "import sys; sys.exit(4)"), failure_exit_codes=(1,)
        )
        result = CommandCheck("tests", config, LocalSandbox()).run(tmp_path)
        assert result.status is CheckStatus.ERROR
        assert not result.passed and not result.failed


class TestTutorialCheck:
    """A document project's sections, whose code blocks run against another repository."""

    @staticmethod
    def project(path: Path, sections: dict[str, str]) -> Path:
        git = Git()
        (path / "sections").mkdir(parents=True)
        for name, text in sections.items():
            (path / "sections" / name).write_text(text)
        git.run(path, "init", "-q", "--initial-branch", "reviewed")
        git.run(path, "add", ".")
        git.run(path, "commit", "-qm", "reviewed")
        git.run(path, "checkout", "-qb", "work")
        return path

    @staticmethod
    def change(path: Path, name: str, text: str) -> None:
        (path / "sections" / name).write_text(text)
        Git().run(path, "commit", "-qam", "change")

    def check(self, tmp_path: Path) -> tuple[TutorialCheck, Path]:
        target = TutorialRepository.target(tmp_path / "target")
        project = self.project(
            tmp_path / "project",
            {
                "01-install.md": "# Install\n\n```bash\ncat data.txt\n```\n",
                "02-use.md": "# Use\n\n```bash\ncat missing.txt\n```\n\n```bash\necho after\n```\n",
            },
        )
        return TutorialCheck("tutorial", target, TutorialRun(LocalSandbox(), 60, scratch=tmp_path)), project

    def test_reads_the_sections_in_order_and_names_the_file_of_the_failing_block(
        self, tmp_path: Path
    ) -> None:
        check, project = self.check(tmp_path)
        report = check.report(project)
        assert report.passing == 1
        failed = report.failure
        assert failed is not None and (failed.block.index, failed.block.file) == (2, "sections/02-use.md")

    def test_a_change_passes_when_no_fewer_blocks_pass(self, tmp_path: Path) -> None:
        check, project = self.check(tmp_path)
        self.change(project, "02-use.md", "# Use\n\n```bash\ncat data.txt\n```\n\n```bash\necho after\n```\n")
        result = check.run(project)
        assert result.passed and not result.done  # a writer's task is never skipped for it
        assert result.output.startswith("3 of 3 runnable blocks pass, against 1 on reviewed: none lost")

    def test_a_change_that_breaks_a_block_that_ran_is_refused(self, tmp_path: Path) -> None:
        check, project = self.check(tmp_path)
        self.change(project, "01-install.md", "# Install\n\n```bash\nfalse\n```\n")
        result = check.run(project)
        assert result.failed
        assert "0 of 3 runnable blocks pass, against 1 on reviewed" in result.output
        assert "sections/01-install.md" in result.output
