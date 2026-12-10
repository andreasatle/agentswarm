"""The baseline a tutorial from a repository is compared with, at equal footing (docs/design/repo-tutorial.md,
step 6; RESEARCH.md P8): one call to a strong model, given the same brief as the swarm's writers and the same
files the exam's questioner reads (the repository's text files at a commit, tests cut first, and its map),
writing the whole tutorial at once. It is scored by the same measures: its code blocks run
(`check-tutorial`), and the hidden exam (`tutorial-exam`)."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.evaluation.exam import RepositoryFile, RepositoryQuestioner
from agentswarm.llm.workers import Worker
from agentswarm.workspace.git import Commit
from agentswarm.workspace.repomap import RepoMap


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BaselineRequest(Frozen):
    """The payload the baseline's writer receives."""

    brief: str  # the swarm's own tutorial brief, for the same reader
    repository: str
    map: str
    files: tuple[RepositoryFile, ...]


class BaselineTutorial(Frozen):
    markdown: str = Field(description="the whole tutorial, in Markdown, with its code blocks fenced")


class TutorialBaseline:
    """One strong call writes the tutorial the swarm writes in many."""

    INSTRUCTIONS = """\
You write a tutorial for a code repository, as the brief in the data asks, from the repository's files and
its map in the data. Write the whole tutorial in Markdown, with a title. Every command and code example is
a fenced code block with its language (bash, python, ...), and runs as written, in order, from the
repository's root, with no network keys; a block that can't run there gets the line
<!-- not run: why --> just before it. Label output that is not meant to run as text. Cite the file a
statement about the code comes from by its path, in backticks."""

    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    async def write(self, repository: Path, commit: str, brief: str) -> str:
        at = Commit(repository.expanduser(), commit)
        request = BaselineRequest(
            brief=brief,
            repository=at.path.name,
            map=RepoMap(at).render(),
            files=tuple(RepositoryQuestioner.files(at)),
        )
        written = await self._worker.run(self.INSTRUCTIONS, request, BaselineTutorial)
        return written.markdown.strip() + "\n"
