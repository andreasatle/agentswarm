"""A git repository as a document's sources, for a tutorial or README written from it (goal 18,
docs/design/repo-tutorial.md, step 2).

The repository is read at one commit, never checked out or changed. Each text file becomes one source, its
lines numbered so a statement can cite the file and lines; a map of the repository (its files, and the
classes and functions of its Python files) is one more source, so a writer sees the whole before the parts.
The commit and the files taken are recorded beside the sources, for the checks that run the tutorial later.
"""

from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from agentswarm.workspace.git import Commit
from agentswarm.workspace.repomap import RepoMap


class Snapshot(BaseModel):
    """What was taken from the repository, kept beside the sources as `.repository.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    FILE: ClassVar[str] = ".repository.json"  # a dotfile: the document import passes it by

    repository: Path
    commit: str
    files: tuple[str, ...]  # each became a source
    skipped: tuple[str, ...]  # binary, generated or too big, each with why

    @classmethod
    def load(cls, sources: Path) -> "Snapshot | None":
        path = sources / cls.FILE
        return cls.model_validate_json(path.read_text()) if path.is_file() else None

    def render(self) -> str:
        lines = [
            f"the repository {self.repository.name} at commit {self.commit[:12]}: "
            f"{len(self.files)} files and its map as sources"
        ]
        if self.skipped:
            lines.append(f"  left out: {'; '.join(self.skipped)}")
        return "\n".join(lines)


class RepositorySources:
    """Writes a repository's files at one commit into a folder of sources."""

    MAP: ClassVar[str] = "repository-map.md"
    MAX_BYTES: ClassVar[int] = 100_000  # a bigger text file is data or generated, not something to explain
    GENERATED: ClassVar[tuple[str, ...]] = (  # lock files: thousands of lines of hashes, nothing to teach
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "Cargo.lock",
        "go.sum",
    )

    def __init__(self, repository: Path, commit: str = "HEAD") -> None:
        self._commit = Commit(repository.expanduser(), commit)

    def write(self, folder: Path) -> Snapshot:
        folder.mkdir(parents=True, exist_ok=True)
        taken: list[str] = []
        skipped: list[str] = []
        for path in self._commit.files():
            why = self.unwanted(path)
            content = self._commit.content(path) if why is None else b""
            why = why or self.unreadable(content)
            if why is not None:
                skipped.append(f"{path} ({why})")
                continue
            (folder / self.source_name(path)).write_text(
                self.numbered(path, self._commit.sha, content.decode())
            )
            taken.append(path)
        (folder / self.MAP).write_text(
            f"Every file of the repository at commit {self._commit.sha[:12]}, with its length; for Python "
            f"files, the classes and functions and the lines they span.\n\n{RepoMap(self._commit).render()}\n"
        )
        snapshot = Snapshot(
            repository=self._commit.path, commit=self._commit.sha, files=tuple(taken), skipped=tuple(skipped)
        )
        (folder / Snapshot.FILE).write_text(snapshot.model_dump_json(indent=2))
        return snapshot

    @classmethod
    def unwanted(cls, path: str) -> str | None:
        """Why a file is left out before it is read, or None."""
        if Path(path).name in cls.GENERATED:
            return "generated"
        return None

    @classmethod
    def unreadable(cls, content: bytes) -> str | None:
        """Why a file's content can't be a source, or None."""
        if len(content) > cls.MAX_BYTES:
            return f"over {cls.MAX_BYTES // 1000} kB"
        try:
            content.decode()
        except UnicodeDecodeError:
            return "binary"
        if b"\0" in content:
            return "binary"
        return "empty" if not content.strip() else None

    @staticmethod
    def source_name(path: str) -> str:
        """The source's file name: the file's own name first, then its folder (`parse.py in src-demo.md` for
        src/demo/parse.py), since the document import keeps only the first 30 characters of a name for its
        citations. The source's first line gives the exact path."""
        where = Path(path)
        folder = "-".join(where.parent.parts)
        return f"{where.name} in {folder}.md" if folder else f"{where.name}.md"

    @staticmethod
    def numbered(path: str, commit: str, text: str) -> str:
        """The file with each line numbered, so a citation can name the lines it rests on."""
        lines = text.splitlines()
        width = len(str(len(lines)))
        body = "\n".join(f"{n:>{width}} | {line}".rstrip() for n, line in enumerate(lines, 1))
        return f"The file `{path}` at commit {commit[:12]}, {len(lines)} lines.\n\n{body}\n"
