import subprocess
from pathlib import Path

from agentswarm.gating.samples import (
    BlockCode,
    BlockKind,
    BlockStatus,
    MarkdownBlocks,
    TutorialOutput,
    TutorialRun,
    TutorialScript,
)
from agentswarm.workspace.sandbox import LocalSandbox

TUTORIAL = """# Demo

Get it:

```bash
git clone https://example.com/demo.git
cd demo
```

## Use

```console
$ echo hello > out.txt
$ cat out.txt
hello
```

```toml
key = "value"
```

<!-- not run: needs an API key -->
```bash
curl https://api.example.com
```

```python
x = 2
```

```pycon
>>> print(x + 1)
3
```
"""


class TestMarkdownBlocks:
    def test_finds_each_block_with_its_kind_section_and_mark(self) -> None:
        blocks = MarkdownBlocks.parse(TUTORIAL)
        assert [b.kind for b in blocks] == [
            BlockKind.SHELL,
            BlockKind.SHELL,
            BlockKind.CONTENT,
            BlockKind.SHELL,
            BlockKind.PYTHON,
            BlockKind.PYTHON,
        ]
        assert [b.section for b in blocks] == ["Demo", "Use", "Use", "Use", "Use", "Use"]
        assert blocks[3].not_run == "needs an API key"
        assert blocks[0].not_run is None
        assert blocks[0].line == 5

    def test_a_block_without_a_language_is_content(self) -> None:
        (block,) = MarkdownBlocks.parse("```\nls\n```\n")
        assert block.kind is BlockKind.CONTENT


class TestBlockCode:
    def test_a_transcript_keeps_only_the_commands(self) -> None:
        block = MarkdownBlocks.parse(TUTORIAL)[1]
        assert BlockCode.shell(block, "demo") == "echo hello > out.txt\ncat out.txt"

    def test_the_readers_clone_and_cd_are_skipped(self) -> None:
        code = BlockCode.shell(MarkdownBlocks.parse(TUTORIAL)[0], "demo")
        assert all(line.startswith(": skipped") for line in code.splitlines())

    def test_a_cd_elsewhere_is_kept(self) -> None:
        (block,) = MarkdownBlocks.parse("```bash\ncd docs\n```\n")
        assert BlockCode.shell(block, "demo") == "cd docs"

    def test_prompts_are_stripped_from_python_sessions(self) -> None:
        block = MarkdownBlocks.parse(TUTORIAL)[5]
        assert BlockCode.python(block) == "print(x + 1)"


class TestTutorialOutput:
    def test_reads_each_blocks_outcome_from_the_markers(self) -> None:
        blocks = MarkdownBlocks.parse("```bash\ntrue\n```\n\n```bash\nfalse\n```\n\n```bash\ntrue\n```\n")
        output = "\n".join(
            [
                f"{TutorialScript.START} 1",
                f"{TutorialScript.OK} 1",
                f"{TutorialScript.START} 2",
                "boom",
                f"{TutorialScript.FAIL} 2 1",
            ]
        )
        outcomes = TutorialOutput.outcomes(blocks, output)
        assert [o.status for o in outcomes] == [
            BlockStatus.PASSED,
            BlockStatus.FAILED,
            BlockStatus.NOT_REACHED,
        ]
        assert outcomes[1].output == "boom"


class TestTutorialRun:
    @staticmethod
    def repository(tmp_path: Path) -> Path:
        repo = tmp_path / "demo"
        repo.mkdir()
        (repo / "data.txt").write_text("42\n")
        for command in (
            ["git", "init", "-q"],
            ["git", "add", "."],
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        ):
            subprocess.run(command, cwd=repo, check=True)
        return repo

    def test_runs_the_tutorial_in_order_with_state_carried_over(self, tmp_path: Path) -> None:
        tutorial = tmp_path / "README.md"
        tutorial.write_text(TUTORIAL + "\n```bash\ncat data.txt && test -f out.txt\n```\n")
        report = TutorialRun(LocalSandbox(), timeout_s=60, scratch=tmp_path).run(
            tutorial, self.repository(tmp_path)
        )
        statuses = [o.status for o in report.outcomes]
        assert statuses == [
            BlockStatus.PASSED,
            BlockStatus.PASSED,
            BlockStatus.CONTENT,
            BlockStatus.MARKED,
            BlockStatus.PASSED,
            BlockStatus.PASSED,  # x from the block before
            BlockStatus.PASSED,  # out.txt from the second block, data.txt from the repository
        ]
        assert report.passed
        assert report.runnable == 5

    def test_the_first_failure_stops_the_run_and_keeps_its_output(self, tmp_path: Path) -> None:
        tutorial = tmp_path / "README.md"
        tutorial.write_text(
            "```bash\necho before\nls missing-file\necho after\n```\n\n```bash\necho never\n```\n"
        )
        report = TutorialRun(LocalSandbox(), timeout_s=60, scratch=tmp_path).run(
            tutorial, self.repository(tmp_path)
        )
        first, second = report.outcomes
        assert first.status is BlockStatus.FAILED
        assert "missing-file" in first.output and "after" not in first.output
        assert second.status is BlockStatus.NOT_REACHED
        assert not report.passed
        assert "0 of 2 runnable blocks passed" in report.render()
