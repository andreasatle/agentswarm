"""The held-out exam of a tutorial written from a repository (measure 3 of docs/design/repo-tutorial.md).

A questioner reads the repository at a commit, never the tutorial, and writes the questions a newcomer would
ask (how to install and run it, how to use it, where things are, how to make a change, how it behaves),
each with its answer and the exact lines of the repository that answer rests on. Plain code keeps only the
questions whose every quote is in the file it names, so the answers come from the code rather than the
questioner's assumptions. The questions are kept apart from the run, where no writer or reviewer reads
them. A reader model then answers each from the tutorial alone and a grader compares its answer with the
questioner's (QuestionScore, as for documents from papers); questions the reader answers without any
tutorial measure the model, not the tutorial, and are dropped once, before the first score.
"""

import json
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.core.domain import QuestionOutcome
from agentswarm.evaluation.qasper import HiddenQuestion
from agentswarm.evaluation.questions import HiddenQuestions, QuestionScore
from agentswarm.evaluation.repository import RepositorySources
from agentswarm.llm.workers import Worker
from agentswarm.teams.analyzer import Quotes
from agentswarm.workspace.git import Commit
from agentswarm.workspace.repomap import RepoMap


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class QuestionKind(StrEnum):
    INSTALL = "install"  # getting it installed and running
    USE = "use"  # calling it: a function, a command, an option, what comes back
    STRUCTURE = "structure"  # where something is, what a part is for
    CHANGE = "change"  # what to edit to make a given change
    BEHAVIOUR = "behaviour"  # what it does on a given input, an error included


class RepositoryFile(Frozen):
    path: str
    text: str


class QuestionerRequest(Frozen):
    """The payload the questioner receives: the repository, never a tutorial about it."""

    repository: str  # its name
    reader: str  # who the tutorial is for and what they know
    count: int  # questions wanted
    map: str  # every file, with the classes and functions of the Python ones
    files: tuple[RepositoryFile, ...]


class Quote(Frozen):
    file: str = Field(description="the file's path in the repository, as the data names it")
    quote: str = Field(description="exact words copied from that file: a line or a few lines")


class WrittenQuestion(Frozen):
    kind: QuestionKind
    question: str = Field(description="as the reader would ask it, without naming files they wouldn't know")
    answer: str = Field(description="the correct answer in a sentence or two: names, commands, values")
    evidence: tuple[Quote, ...] = Field(
        min_length=1, max_length=3, description="the lines of the repository the answer rests on"
    )


class WrittenQuestions(Frozen):
    """The questions, each answered from the repository and backed by quotes."""

    questions: tuple[WrittenQuestion, ...]


class Exam(Frozen):
    """What the questioner wrote and plain code kept, kept beside the questions as `exam.json`."""

    FILE: ClassVar[str] = "exam.json"
    QUESTIONS: ClassVar[str] = "questions.json"  # the kept ones as hidden questions, for QuestionScore

    repository: str
    commit: str
    kept: tuple[WrittenQuestion, ...]
    dropped: tuple[str, ...]  # each question dropped, with why

    def hidden(self) -> list[HiddenQuestion]:
        return [
            HiddenQuestion(id=f"q{n:02d}", paper=self.repository, question=q.question, answers=(q.answer,))
            for n, q in enumerate(self.kept, 1)
        ]

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / self.FILE).write_text(self.model_dump_json(indent=2))
        path = folder / self.QUESTIONS
        path.write_text(json.dumps([q.model_dump() for q in self.hidden()], indent=1))
        return path

    def render(self) -> str:
        counts = {k: sum(q.kind is k for q in self.kept) for k in QuestionKind}
        lines = [
            f"{len(self.kept)} questions about {self.repository} at {self.commit[:12]}: "
            + ", ".join(f"{n} {k}" for k, n in counts.items() if n)
        ]
        lines += [f"  dropped: {d}" for d in self.dropped]
        return "\n".join(lines)


class RepositoryQuestioner:
    """Writes the exam from the repository alone."""

    LIMIT: ClassVar[int] = 300_000  # characters of files given; the tests go first when it is over
    INSTRUCTIONS = """\
You write an exam for a tutorial about a code repository, given in the data with the reader it is for. You
see the repository, never the tutorial. Write the questions this reader would need answered to install it,
run it, use it, find their way in it and make a first change to it, as many as the data asks for, spread
over the kinds (install, use, structure, change, behaviour).

- Answer each question from the repository itself, in a sentence or two, as specifically as the code allows
  (a command, a function's name and what it returns, a file, a value).
- Back every answer with the lines it rests on: quote them exactly as they are in the file, naming its path
  as the data gives it. Prefer code and configuration; a README's statement backs an answer only where the
  code agrees with it.
- Ask what a good tutorial for this reader would teach, not trivia: no line counts, no private helper names
  the reader never meets, no question whose answer is only "it isn't possible".
- Phrase each question as the reader would, without naming files they wouldn't know yet."""

    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    async def write(self, repository: Path, commit: str, reader: str, count: int) -> Exam:
        at = Commit(repository.expanduser(), commit)
        files = self.files(at)
        request = QuestionerRequest(
            repository=at.path.name,
            reader=reader,
            count=count,
            map=RepoMap(at).render(),
            files=tuple(files),
        )
        written = await self._worker.run(self.INSTRUCTIONS, request, WrittenQuestions)
        texts = {f.path: f.text for f in files}
        kept: list[WrittenQuestion] = []
        dropped: list[str] = []
        for question in written.questions:
            why = self.unbacked(question, texts) or self.repeated(question, kept)
            if why is None and len(kept) < count:
                kept.append(question)
            else:
                dropped.append(f"{question.question} ({why or 'over the count'})")
        return Exam(repository=at.path.name, commit=at.sha, kept=tuple(kept), dropped=tuple(dropped))

    @classmethod
    def files(cls, at: Commit) -> list[RepositoryFile]:
        """The text files the sources take; the tests last, so they are cut first when over the limit."""
        found: list[RepositoryFile] = []
        for path in at.files():
            if RepositorySources.unwanted(path) is not None:
                continue
            content = at.content(path)
            if RepositorySources.unreadable(content) is None:
                found.append(RepositoryFile(path=path, text=content.decode()))
        found.sort(key=lambda f: cls.is_test(f.path))  # stable: the rest keep their order
        kept: list[RepositoryFile] = []
        size = 0
        for file in found:
            if size + len(file.text) > cls.LIMIT:
                continue
            kept.append(file)
            size += len(file.text)
        return kept

    @staticmethod
    def is_test(path: str) -> bool:
        parts = Path(path).parts
        return "tests" in parts or "test" in parts or Path(path).name.startswith("test_")

    @staticmethod
    def unbacked(question: WrittenQuestion, texts: dict[str, str]) -> str | None:
        for quote in question.evidence:
            text = texts.get(quote.file)
            if text is None:
                return f"quotes {quote.file}, which isn't a file given"
            if len(Quotes.normal(quote.quote)) < Quotes.MIN_LENGTH:
                return f"its quote from {quote.file} is too short to show anything"
            if Quotes.normal(quote.quote) not in Quotes.normal(text):
                return f"its quote isn't in {quote.file}"
        return None

    @staticmethod
    def repeated(question: WrittenQuestion, kept: Sequence[WrittenQuestion]) -> str | None:
        asked = Quotes.normal(question.question).lower()
        return "asked already" if any(Quotes.normal(q.question).lower() == asked for q in kept) else None


class TutorialReading(Frozen):
    """The payload a reader receives: a tutorial and one question about the repository it teaches."""

    document: str
    repository: str
    question: str


class RepositoryMemory(Frozen):
    """The payload a reader receives to answer from what it already knows: no tutorial."""

    repository: str
    question: str


class TutorialScore(QuestionScore):
    """QuestionScore with its prompts about a repository and its tutorial instead of a paper."""

    READ = """\
You answer a question about a code repository, named in the data, using only the tutorial in the data. Don't
use anything you know from elsewhere: if the tutorial doesn't answer the question, say it isn't found.

- Answer in a sentence or two, as specifically as the tutorial allows (a command, a name, a value)."""
    REMEMBER = """\
You answer a question about a code repository, named in the data, from what you know, without its code or
documentation. If you don't know the answer, say it isn't found rather than guess.

- Answer in a sentence or two, as specifically as you can (a command, a name, a value)."""
    GRADE = """\
You grade an answer to a question about a code repository against a reference answer written by someone who
read its code.

- The answer is correct if it agrees in substance with the reference: the same command, name, file or value,
  or the same yes or no. Wording doesn't matter; a vaguer answer that misses what the reference states is
  not correct, and neither is one that adds a claim contradicting it."""

    async def answered(
        self, document: str, questions: Sequence[HiddenQuestion], titles: dict[str, str] | None = None
    ) -> list[QuestionOutcome]:
        found: list[QuestionOutcome] = []
        for question in questions:
            request = TutorialReading(
                document=document, repository=question.paper, question=question.question
            )
            correct, answer = await self.decided(self.READ, request, question)
            found.append(QuestionOutcome(id=question.id, correct=correct, answer=answer))
        return found

    async def remembered(self, titles: dict[str, str], questions: Sequence[HiddenQuestion]) -> list[bool]:
        found: list[bool] = []
        for question in questions:
            request = RepositoryMemory(repository=question.paper, question=question.question)
            found.append((await self.decided(self.REMEMBER, request, question))[0])
        return found


class ExamResult(Frozen):
    document: str
    outcomes: tuple[QuestionOutcome, ...]
    memorized: tuple[str, ...]  # the ids left out: answered without any tutorial

    @property
    def correct(self) -> int:
        return sum(o.correct for o in self.outcomes)

    def render(self, questions: Sequence[HiddenQuestion]) -> str:
        asked = {q.id: q for q in questions}
        lines = [
            f"{self.document}: {self.correct} of {len(self.outcomes)} questions answered correctly"
            + (f" ({len(self.memorized)} left out, answered without it)" if self.memorized else "")
        ]
        for o in self.outcomes:
            lines.append(f"  {'right' if o.correct else 'wrong'}  {o.id}  {asked[o.id].question}")
        return "\n".join(lines)


class TutorialExam:
    """A tutorial scored by the exam's questions; those answered from memory are found once, then kept."""

    def __init__(self, questions: HiddenQuestions, score: TutorialScore) -> None:
        self._questions = questions
        self._score = score

    async def take(self, document: Path) -> ExamResult:
        questions = self._questions.all()
        memorized = self._questions.memorized()
        if memorized is None:
            known = await self._score.remembered({}, questions)
            memorized = {q.id for q, k in zip(questions, known, strict=True) if k}
            self._questions.remember(sorted(memorized))
        asked = [q for q in questions if q.id not in memorized]
        outcomes = await self._score.answered(document.read_text(), asked)
        return ExamResult(
            document=document.name, outcomes=tuple(outcomes), memorized=tuple(sorted(memorized))
        )
