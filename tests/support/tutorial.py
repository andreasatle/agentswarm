from pathlib import Path

from agentswarm.core.config import SandboxConfig, SandboxKind, TutorialTarget
from agentswarm.core.domain import Level
from agentswarm.workspace.git import Git


class TutorialRepository:
    """A small repository a tutorial is about: one data file, one commit."""

    @staticmethod
    def target(path: Path, level: str = "reviewed") -> TutorialTarget:
        git = Git()
        path.mkdir(parents=True)
        (path / "data.txt").write_text("42\n")
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "first")):
            git.run(path, *args)
        return TutorialTarget(
            repository=path,
            commit=git.run(path, "rev-parse", "HEAD"),
            level=Level(level),
            sandbox=SandboxConfig(kind=SandboxKind.LOCAL),
        )
