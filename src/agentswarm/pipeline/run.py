"""A document run's data: what the user asked for, how far it got, and what it waits for."""

import os
import re
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentswarm.evaluation.papers import PaperSource
from agentswarm.evaluation.redteam import Finding


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RunRequest(Frozen):
    """What the user sets when starting a run: the only decisions taken before the first approval."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,59}$")
    topic: str
    reader: str  # who it is for and what they know
    budget: float = Field(gt=0)  # dollars for the whole run, every stage included
    source: PaperSource = PaperSource.OPENALEX
    words: int | None = None  # None: the policy's default
    urls: tuple[str, ...] = ()  # pages to include as they are
    files: tuple[Path, ...] = ()  # the user's own documents; given, no search is made
    repository: Path | None = None  # a git repository whose files are the sources (a tutorial from it)
    commit: str = "HEAD"  # the repository's commit; the sources record the commit it named
    goal: str | None = None  # the whole brief in the user's words; None: the policy's template
    policy: Path | None = None  # a policy file instead of the default, kept for the run's later stages
    # the pauses it may hand over are answered by the stand-in, not waited on (docs/design/outer-loop.md; the
    # user, 2026-12-17: "fully automatic from the start"); the ones about money stay the user's
    stand_in: bool = False

    @staticmethod
    def slug(topic: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:40].strip("-") or "document"


class Stage(StrEnum):
    STARTED = "started"
    SCOPE = "scope"  # the questions planned, waiting for the user's approval
    SOURCES = "sources"  # found, waiting for the user's approval
    WRITING = "writing"
    CHECKING = "checking"
    PUBLISHING = "publishing"  # written and checked, waiting for the user's approval
    PUBLISHED = "published"
    STOPPED = "stopped"


class Choice(StrEnum):
    """The answers a waiting run accepts."""

    YES = "yes"  # approve (the sources, the publishing)
    STOP = "stop"  # end the run here
    RETRY = "retry"  # a failed section: try it again
    ACCEPT = "accept"  # a failed section: take it as it is
    DROP = "drop"  # a failed section: leave it out
    BUDGET = "budget"  # raise the budget (with the new amount) and go on
    REVISE = "revise"  # at the publishing: one round of the ticked findings and the user's instructions
    SEARCH = "search"  # at the sources: search for what the user's lines name, add what fits, ask again
    EARLIER = "earlier"  # at the publishing: publish the best earlier version, from the run's history


class Question(Frozen):
    """What a run waits for: shown to the user, answered with `agentswarm approve`."""

    title: str
    details: str
    choices: tuple[Choice, ...]
    items: tuple[str, ...] = ()  # what the user may untick, numbered from 1 (questions, or findings to fix)
    instructions: bool = False  # it takes the user's own instructions for the writers (the publishing)
    searches: bool = False  # it takes searches of the user's own, one a line (the sources)
    # for a stand-in in the user's seat (control/stand_in.py): what a good answer meets, the files worth
    # reading first (relative to the run's folder), and whether it may answer at all, never where money is
    # spent (the user, 2026-12-17: some decisions are always a person's)
    criteria: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    delegable: bool = False

    @model_validator(mode="after")
    def money_is_a_persons(self) -> "Question":
        if self.delegable and Choice.BUDGET in self.choices:
            raise ValueError("a question about the budget is a person's to answer")
        return self


class AuditResult(Frozen):
    supported: int
    partly: int
    unsupported: int
    unruled: int
    # after a round of the user's changes the audit rules on the changed statements only: the counts above are
    # of the new ones, and the share is the last audit's, moved by them and by the ones they replaced
    moved: float | None = None
    error: float = (
        0.0  # the standard error of the moves since the last whole audit, from sampling the changes
    )
    summary: str = ""  # that audit in words
    # the statements it ruled short of full support, as findings to fix at the publishing pause
    lacking: tuple[Finding, ...] = ()

    @property
    def total(self) -> int:
        return self.supported + self.partly + self.unsupported + self.unruled

    @property
    def share(self) -> float:
        """Fully supported, of the statements ruled on (or the last audit's share, moved by the changes)."""
        if self.moved is not None:
            return self.moved
        ruled = self.supported + self.partly + self.unsupported
        return self.supported / ruled if ruled else 0.0

    def render(self) -> str:
        if self.moved is not None:
            return f"{self.share:.0%} of cited statements fully supported, by estimate: {self.summary}"
        return (
            f"{self.supported} of {self.total} cited statements fully supported ({self.share:.0%}), "
            f"{self.partly} partly, {self.unsupported} not"
        )


class Answer(Frozen):
    """The user's answer to a waiting run."""

    choice: Choice
    budget: float | None = None  # with Choice.BUDGET: the new total
    drop: tuple[int, ...] = ()  # the items unticked, by number: questions left out, findings not to fix
    add: tuple[
        str, ...
    ] = ()  # the user's own questions (at the scope), instructions (with revise) or searches, one each
    # with Choice.YES at the publishing: the document's title as the user set it (the user, 2026-11-26: the
    # writers' title ran twice as long as wanted, and nothing before publishing could change it)
    title: str | None = None
    # who answered: None for the user, else the stand-in's model, with what it checked and why
    by: str | None = None
    checks: tuple[str, ...] = ()
    reasons: str | None = None


class Material(Frozen):
    """What a section lacked for the changes, searched for before they are made."""

    section: str  # the section's title
    lacks: str  # what no source covered
    files: tuple[str, ...]  # the sources found for it, in the run's sources folder; none: nothing fit


class Revision(Frozen):
    """One round of changes the user asked for at the publishing pause, after reading the document: the red
    team's findings they kept ticked, and their own instructions, each about a place (a quoted passage or a
    section's title in it) or, naming none, the whole document (docs/design/outer-loop.md: inspect, then act;
    the user, 2026-11-23: "some things are taste rather than correct or not")."""

    findings: tuple[Finding, ...] = ()
    instructions: tuple[str, ...] = ()
    material: tuple[Material, ...] = ()  # what they needed that no source held, once searched for


class DocumentRun(BaseModel):
    """The run's state, kept by LangGraph's checkpointer between the user's commands."""

    model_config = ConfigDict(extra="forbid")

    request: RunRequest
    folder: Path  # everything the run makes: sources/, project/, board/
    stage: Stage = Stage.STARTED
    document: Path | None = None
    audits: tuple[AuditResult, ...] = ()
    reviews: int = 0  # facts rounds done
    page: Path | None = None
    # what the document must answer, as the planner proposed them and the user approved (docs/design/
    # outer-loop.md: the moe-systems runs answered a misread topic, which nobody saw until the document)
    questions: tuple[str, ...] = ()
    listing: str = ""  # the sources found, as the user is shown them
    sections: int = 0
    failed: tuple[str, ...] = ()  # sections that failed their checks, one line each
    blocked: (
        Literal["scope", "find", "search", "write", "audit", "review", "checked", "gather", "revise"] | None
    ) = None  # a stage the budget wouldn't fit
    need: float = 0.0  # what that stage is expected to cost
    held: str | None = None  # why that stage stopped short, when a limit refused it partway
    notes: tuple[str, ...] = ()  # what happened, for the user, in order
    answer: Answer | None = None  # the last answer given at a pause
    flaws: tuple[
        Finding, ...
    ] = ()  # the red team's findings on the finished document, shown at the publishing
    revision: Revision | None = None  # the changes the user asked for, until they are made
    revisions: int = 0  # rounds of the user's changes made
    asked: tuple[str, ...] = ()  # searches asked for at the sources pause, until they are run
    searches: int = 0  # rounds of searches asked for at the sources pause, run
    sought: tuple[str, ...] = ()  # what the changes needed and no search found a source for
    title: str | None = (
        None  # the title the user gave at the publishing, put on the page in place of the writers'
    )

    @property
    def heading(self) -> str:
        """The document's title as it stands: its first line, without the heading's mark."""
        if self.document is None or not self.document.is_file():
            return ""
        first = self.document.read_text().split("\n", 1)[0]
        return first.lstrip("# ").strip() if first.startswith("#") else ""

    @property
    def headline(self) -> str:
        """What the studio shows as the run's heading: the document's title once there is one, else the
        topic's first sentence, cut short (the user, 2026-12-11: a whole brief as a heading went unread)."""
        if self.title or self.heading:
            return self.title or self.heading
        most = 110  # characters (a constant on the class would be read by LangGraph as part of the state)
        topic = " ".join(self.request.topic.split())
        first = re.split(r"(?<=[.?!])\s", topic, maxsplit=1)[0]
        return first if len(first) <= most else first[:most].rsplit(" ", 1)[0] + "…"

    @property
    def sources(self) -> Path:
        return self.folder / "sources"

    @property
    def project(self) -> Path:
        return self.folder / "project"

    @property
    def board(self) -> Path:
        return self.folder / "board"


class Working:
    """A step running now: a marker in the run's folder holding the id of the process running it. Without
    it, a step in progress in another process looked like one an error had stopped (2026-11-10: `runs` said
    "stopped by an error (retry it)" while the writers worked, and a retry would have started a second)."""

    NAME: ClassVar[str] = ".running"

    def __init__(self, folder: Path) -> None:
        self._path = folder / self.NAME

    def __enter__(self) -> "Working":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *exc: object) -> None:
        self._path.unlink(missing_ok=True)

    def active(self) -> bool:
        """Whether the process that left the marker is alive (a marker left by a killed process is not)."""
        try:
            pid = int(self._path.read_text().strip())
        except (OSError, ValueError):
            return False
        try:
            os.kill(pid, 0)  # no signal: only whether the process exists
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # it exists, under another user
        return True


class RunView(BaseModel):
    """A run as the user sees it, for the commands and the studio: its state, its cost, what it waits for (the
    reading list as the folder holds it now), and where an error stopped it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run: DocumentRun
    spent: float
    question: Question | None = None
    failure: str | None = None  # "<step>: <error>" when an error stopped it
    running: bool = False  # a step is in progress now, in some process
    step: str | None = None  # the step the run is at, by its name in the graph; None at a pause or the end
