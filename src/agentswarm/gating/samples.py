"""Running a tutorial's code blocks: the hard check for a repository's documentation (repo-tutorial.md).

A README or tutorial makes claims a reader acts on: "run this, and you get that". Most of them can be tried.
`TutorialRun` takes a Markdown file, finds its fenced code blocks, and runs the shell and Python ones in
order in one sandboxed shell that starts at the root of a clean copy of the repository, so state carries
from block to block as it does for a reader at a terminal (a `cd`, an installed package, a variable). The
first failing block stops the run: later blocks usually depend on it, and their failures would only repeat
it. Each block gets an outcome; a failure keeps the end of its output, which is what a writer needs to fix
it.

Conventions, which a tutorial's writer is told:

- The run starts in the repository's root, so a `git clone` line and a `cd` into the repository's own
  directory are skipped (the reader has to do them; the check already has the copy).
- A block the sandbox can't run (it needs an API key, a GPU, a browser) is marked by an HTML comment on
  the line before it, `<!-- not run: why -->`, and is counted apart, never as a pass.
- Python blocks run cumulatively, each after the ones before it, as a reader's session would; a block of
  `>>>` prompts keeps only the code lines.
- Blocks in other languages (text, toml, json, output) are content, not commands, and are not run.
"""

import re
import subprocess
import tempfile
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from agentswarm.workspace.git import Commit
from agentswarm.workspace.sandbox import Sandbox


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BlockKind(StrEnum):
    SHELL = "shell"
    PYTHON = "python"
    CONTENT = "content"  # shown to the reader, not run


class CodeBlock(Frozen):
    index: int  # 1-based, in document order, counting every fenced block
    kind: BlockKind
    language: str  # the fence's info string, as written
    text: str
    line: int  # 1-based line of the opening fence
    section: str  # the nearest heading above it, "" before the first
    not_run: str | None = None  # the reason given in a `<!-- not run: ... -->` comment
    file: str = ""  # the file it is in, for a document kept in several (a section file)


class BlockStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_REACHED = "not reached"  # an earlier block failed, or the run timed out before it
    MARKED = "marked not run"  # the tutorial says the sandbox can't run it, and why
    CONTENT = "content"


class BlockOutcome(Frozen):
    block: CodeBlock
    status: BlockStatus
    output: str = ""  # the end of what the block printed; kept for failures


class TutorialReport(Frozen):
    document: str
    outcomes: tuple[BlockOutcome, ...]
    timed_out: bool = False

    def count(self, status: BlockStatus) -> int:
        return sum(1 for o in self.outcomes if o.status is status)

    @property
    def runnable(self) -> int:
        """Blocks the check is meant to run: everything but content and blocks marked not run."""
        return sum(1 for o in self.outcomes if o.status not in (BlockStatus.CONTENT, BlockStatus.MARKED))

    @property
    def passing(self) -> int:
        return self.count(BlockStatus.PASSED)

    @property
    def passed(self) -> bool:
        return self.passing == self.runnable

    @property
    def failure(self) -> BlockOutcome | None:
        """The block that stopped the run, if one did."""
        return next((o for o in self.outcomes if o.status is BlockStatus.FAILED), None)

    def render(self) -> str:
        lines = [
            f"{self.document}: {self.count(BlockStatus.PASSED)} of {self.runnable} runnable blocks passed"
            + (f", {self.count(BlockStatus.MARKED)} marked not run" if self.count(BlockStatus.MARKED) else "")
            + (" (the run timed out)" if self.timed_out else "")
        ]
        for o in self.outcomes:
            if o.status is BlockStatus.CONTENT:
                continue
            b = o.block
            where = (
                f"block {b.index} ({b.kind}, "
                + (f"{b.file} " if b.file else "")
                + f"line {b.line}"
                + (f", '{b.section}'" if b.section else "")
                + ")"
            )
            reason = f": {b.not_run}" if o.status is BlockStatus.MARKED and b.not_run else ""
            lines.append(f"  {where}: {o.status}{reason}")
            if o.status is BlockStatus.FAILED and o.output:
                lines.extend("      " + line for line in o.output.splitlines())
        return "\n".join(lines)


class MarkdownBlocks:
    """The fenced code blocks of a Markdown text, with their kind, place and any not-run mark."""

    SHELL = frozenset({"bash", "sh", "shell", "zsh", "console", "shell-session"})
    PYTHON = frozenset({"python", "py", "python3", "pycon"})
    FENCE = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
    HEADING = re.compile(r"^ {0,3}#{1,6}\s+(?P<title>.*?)\s*#*\s*$")
    NOT_RUN = re.compile(r"<!--\s*not run:\s*(?P<why>.*?)\s*-->", re.IGNORECASE)

    @classmethod
    def document(cls, files: Sequence[tuple[str, str]]) -> list[CodeBlock]:
        """The blocks of a document kept in several files, (name, text) in reading order, numbered across."""
        blocks: list[CodeBlock] = []
        for name, text in files:
            blocks += cls.parse(text, name, len(blocks))
        return blocks

    @classmethod
    def parse(cls, text: str, file: str = "", start: int = 0) -> list[CodeBlock]:
        blocks: list[CodeBlock] = []
        lines = text.splitlines()
        section = ""
        index = start
        i = 0
        while i < len(lines):
            opening = cls.FENCE.match(lines[i])
            if opening is None:
                heading = cls.HEADING.match(lines[i])
                if heading is not None:
                    section = heading["title"]
                i += 1
                continue
            fence = opening["fence"]
            language = (
                opening["info"].strip().split(" ")[0].strip("{}").lower() if opening["info"].strip() else ""
            )
            body: list[str] = []
            j = i + 1
            while j < len(lines) and not (
                lines[j].lstrip().startswith(fence[0] * len(fence)) and lines[j].strip().strip(fence[0]) == ""
            ):
                body.append(lines[j])
                j += 1
            index += 1
            blocks.append(
                CodeBlock(
                    index=index,
                    kind=cls.kind(language),
                    language=language,
                    text="\n".join(body),
                    line=i + 1,
                    section=section,
                    not_run=cls.mark(lines, i),
                    file=file,
                )
            )
            i = j + 1
        return blocks

    @classmethod
    def kind(cls, language: str) -> BlockKind:
        if language in cls.SHELL:
            return BlockKind.SHELL
        if language in cls.PYTHON:
            return BlockKind.PYTHON
        return BlockKind.CONTENT

    @classmethod
    def mark(cls, lines: Sequence[str], fence: int) -> str | None:
        """The reason in a not-run comment on the nearest non-blank line above the fence, if there is one."""
        k = fence - 1
        while k >= 0 and not lines[k].strip():
            k -= 1
        if k < 0:
            return None
        found = cls.NOT_RUN.search(lines[k])
        return found["why"] if found is not None else None


class BlockCode:
    """What runs for a block: prompts stripped, output lines dropped, the reader's own steps skipped."""

    CLONE = re.compile(r"^\s*git\s+clone\b")

    @classmethod
    def shell(cls, block: CodeBlock, repository: str) -> str:
        text = block.text
        if block.language in ("console", "shell-session") or any(
            line.startswith("$ ") for line in text.splitlines()
        ):
            # A transcript: commands follow a "$ " prompt, everything else is output.
            text = "\n".join(line[2:] for line in text.splitlines() if line.startswith("$ "))
        kept: list[str] = []
        for line in text.splitlines():
            if cls.CLONE.match(line) or cls.into_repository(line, repository):
                kept.append(f": skipped, the check starts in the repository: {line.strip()!r}")
            else:
                kept.append(line)
        return "\n".join(kept)

    @staticmethod
    def into_repository(line: str, repository: str) -> bool:
        parts = line.split()
        return (
            len(parts) == 2 and parts[0] == "cd" and parts[1].rstrip("/") in (repository, f"./{repository}")
        )

    @staticmethod
    def python(block: CodeBlock) -> str:
        lines = block.text.splitlines()
        if block.language == "pycon" or any(line.startswith(">>> ") for line in lines):
            return "\n".join(line[4:] for line in lines if line.startswith((">>> ", "... ")))
        return block.text


class TutorialScript:
    """One bash script that runs the blocks in order and marks where each starts and how it ends.

    `set -e` with an ERR trap stops at the first failing command of a block, wherever it is in the block,
    while the shell's state (directory, variables, an activated virtual environment) carries on to the next.
    """

    START = "::agentswarm-block-start"
    OK = "::agentswarm-block-ok"
    FAIL = "::agentswarm-block-fail"
    SESSION = ".agentswarm-session.py"  # the Python blocks so far, replayed before each new one

    @classmethod
    def build(cls, blocks: Sequence[CodeBlock], repository: str) -> str:
        parts = [
            "set -eE",
            f"trap 'code=$?; echo; echo \"{cls.FAIL} $current $code\"; exit 0' ERR",
            "current=0",
            f": > {cls.SESSION}",
        ]
        for block in blocks:
            if block.kind is BlockKind.CONTENT or block.not_run is not None:
                continue
            parts.append(f"current={block.index}")
            parts.append(f'echo "{cls.START} {block.index}"')
            if block.kind is BlockKind.SHELL:
                parts.append(BlockCode.shell(block, repository))
            else:
                delimiter = f"AGENTSWARM_PYTHON_{block.index}"
                parts.append(f"cat >> {cls.SESSION} <<'{delimiter}'\n{BlockCode.python(block)}\n{delimiter}")
                parts.append(f"python {cls.SESSION}")
            parts.append(f'echo; echo "{cls.OK} {block.index}"')
        return "\n".join(parts) + "\n"


class TutorialOutput:
    """Each block's outcome, read back from the markers in the script's output."""

    TAIL = 40  # lines of a failing block's output kept

    @classmethod
    def outcomes(cls, blocks: Sequence[CodeBlock], output: str) -> list[BlockOutcome]:
        printed: dict[int, list[str]] = {}
        ended: dict[int, BlockStatus] = {}
        current: int | None = None
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == TutorialScript.START and parts[1].isdigit():
                current = int(parts[1])
                printed[current] = []
            elif (
                len(parts) >= 2
                and parts[0] in (TutorialScript.OK, TutorialScript.FAIL)
                and parts[1].isdigit()
            ):
                ended[int(parts[1])] = (
                    BlockStatus.PASSED if parts[0] == TutorialScript.OK else BlockStatus.FAILED
                )
                current = None
            elif current is not None:
                printed[current].append(line)
        result: list[BlockOutcome] = []
        for block in blocks:
            if block.kind is BlockKind.CONTENT:
                result.append(BlockOutcome(block=block, status=BlockStatus.CONTENT))
            elif block.not_run is not None:
                result.append(BlockOutcome(block=block, status=BlockStatus.MARKED))
            else:
                status = ended.get(block.index, BlockStatus.NOT_REACHED)
                if block.index in printed and block.index not in ended:
                    status = BlockStatus.FAILED  # started and never ended: the run died or timed out in it
                tail = "\n".join(printed.get(block.index, [])[-cls.TAIL :]).strip()
                result.append(
                    BlockOutcome(
                        block=block, status=status, output=tail if status is BlockStatus.FAILED else ""
                    )
                )
        return result


class RepositoryCopy:
    """A clean copy of a repository's tracked files at one commit, in a directory named like it."""

    def __init__(self, repository: Path, commit: str = "HEAD") -> None:
        self._commit = Commit(repository, commit)

    def export(self, into: Path) -> Path:
        target = into / self._commit.path.name
        target.mkdir(parents=True)
        subprocess.run(["tar", "-x", "-C", str(target)], input=self._commit.archive(), check=True)
        return target


class TutorialRun:
    """Runs a tutorial's blocks against a repository in a sandbox and reports each block's outcome."""

    IMAGE = "agentswarm/sandbox-tutorial:3.13"  # docker/sandbox-tutorial.Dockerfile

    def __init__(self, sandbox: Sandbox, timeout_s: float = 900.0, scratch: Path | None = None) -> None:
        self._sandbox = sandbox
        self._timeout_s = timeout_s
        self._scratch = (
            scratch if scratch is not None else Path.home()
        )  # colima mounts only the home directory

    def run(self, tutorial: Path, repository: Path, commit: str = "HEAD") -> TutorialReport:
        return self.run_blocks(MarkdownBlocks.parse(tutorial.read_text()), tutorial.name, repository, commit)

    def run_blocks(
        self, blocks: Sequence[CodeBlock], document: str, repository: Path, commit: str = "HEAD"
    ) -> TutorialReport:
        with tempfile.TemporaryDirectory(dir=self._scratch, prefix=".agentswarm-tutorial-") as scratch:
            copy = RepositoryCopy(repository, commit).export(Path(scratch))
            script = TutorialScript.build(blocks, copy.name)
            (copy / ".agentswarm-tutorial.sh").write_text(script)
            result = self._sandbox.run(["bash", ".agentswarm-tutorial.sh"], copy, self._timeout_s)
        return TutorialReport(
            document=document,
            outcomes=tuple(TutorialOutput.outcomes(blocks, result.output)),
            timed_out=result.timed_out,
        )
