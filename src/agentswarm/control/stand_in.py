"""The stand-in: a model in a person's seat, answering the pauses a run may hand it
(docs/design/outer-loop.md, "The stand-in"; the user, 2026-12-17: "just takes the role of a human to approve
things that should be approved ... not specific to writing").

It knows nothing of documents or code. A pause brings everything a careful person would need: what is asked,
the choices and what each means, the items that may be unticked, the criteria a good answer meets, and the
evidence, as files under one folder. Its tools are a careful person's: list, read and search those files, and
calculate. What a pause is about lives in the pause; a pause that doesn't say enough is fixed where it is
asked.

The safeguard is the pause's own: `delegable` is set by the code that asks, never by the stand-in, and is off
by default, so anything with money, messages or effects outside the run stays a person's (the user,
2026-12-17: "if we would have a cc transaction for instance which I would always want to have a say").
"""

import ast
import math
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.llm.workers import CutOff, InvalidAnswer, Worker
from agentswarm.workspace.files import ConfinedFiles, UnsafePath


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PauseChoice(Frozen):
    name: str  # what the answer says, e.g. "yes", "revise"
    meaning: str  # what it does, in plain words


class Pause(Frozen):
    """A question a run waits on, as a person sees it, with what a stand-in needs to answer it."""

    title: str
    details: str
    choices: tuple[PauseChoice, ...]
    items: tuple[str, ...] = ()  # what may be unticked, numbered from 1
    text: str | None = None  # what lines of text the answer may add (own questions, instructions); None: none
    criteria: tuple[str, ...] = ()  # what a good answer meets
    evidence: tuple[str, ...] = ()  # files or folders worth reading first, relative to the folder
    # whether a stand-in may answer it at all: set by the code that asks, off unless it is safe to hand over
    delegable: bool = False


class StandInRequest(Frozen):
    goal: str  # what the run is for, in its owner's words
    pause: Pause


class StandInReply(Frozen):
    """The stand-in's answer, with its reasons and what it checked: shown wherever a person's answer is."""

    checks: tuple[str, ...] = Field(
        description="each thing you verified before deciding, and what you found: the file and the passage, "
        "or the calculation and its result"
    )
    choice: str = Field(description="the name of one of the pause's choices")
    untick: tuple[int, ...] = Field(default=(), description="the numbers of the items to untick, if any")
    # named as the pause's own `text`, and always asked for: as an optional `add` it was left empty in 4 of 26
    # rounds of changes, the instructions in the reasons, where no writer saw them ("I can't place them in the
    # text field", ai-in-production; ai-products, 2026-12-24)
    text: tuple[str, ...] = Field(
        description="the lines the pause's `text` asks for, empty when it asks for none or you have none: "
        "the only words of yours that whoever does the work is given, so every change you ask for beyond the "
        "ticked items stands here"
    )
    reasons: str = Field(
        description="why this choice, in two or three sentences a person can check; kept for the record and "
        "passed on to nobody, so it holds no instruction"
    )


class NotForTheStandIn(ValueError):
    """The pause stays a person's: not delegable, or the stand-in's reply doesn't fit it."""


class Calculator:
    """Arithmetic on numbers, and the functions a careful reader checks a text's numbers with; nothing else
    (no names, no attributes, no calls but these)."""

    BINARY: ClassVar[dict[type[ast.operator], Callable[[float, float], float]]] = {
        ast.Add: lambda a, b: a + b,
        ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b,
        ast.Pow: lambda a, b: a**b,
        ast.Mod: lambda a, b: a % b,
    }
    UNARY: ClassVar[dict[type[ast.unaryop], Callable[[float], float]]] = {
        ast.USub: lambda a: -a,
        ast.UAdd: lambda a: a,
    }
    FUNCTIONS: ClassVar[dict[str, Callable[[Sequence[float]], float]]] = {
        "exp": lambda xs: math.exp(xs[0]),
        "log": lambda xs: math.log(xs[0]) if len(xs) == 1 else math.log(xs[0], xs[1]),
        "log2": lambda xs: math.log2(xs[0]),
        "log10": lambda xs: math.log10(xs[0]),
        "sqrt": lambda xs: math.sqrt(xs[0]),
        "abs": lambda xs: abs(xs[0]),
        "round": lambda xs: float(round(xs[0], int(xs[1]) if len(xs) > 1 else None)),
        "min": lambda xs: min(xs),
        "max": lambda xs: max(xs),
        "sum": lambda xs: math.fsum(xs),
    }
    LIMIT = 10_000  # characters of an expression

    @classmethod
    def evaluate(cls, expression: str) -> float:
        if len(expression) > cls.LIMIT:
            raise ValueError("the expression is too long")
        return cls.value(ast.parse(expression, mode="eval").body)

    @classmethod
    def value(cls, node: ast.expr) -> float:
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int | float)
            and not isinstance(node.value, bool)
        ):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in cls.BINARY:
            right = cls.value(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("an exponent that large isn't a check")
            return cls.BINARY[type(node.op)](cls.value(node.left), right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in cls.UNARY:
            return cls.UNARY[type(node.op)](cls.value(node.operand))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in cls.FUNCTIONS
            and node.args
            and not node.keywords
        ):
            return cls.FUNCTIONS[node.func.id]([cls.value(a) for a in node.args])
        raise ValueError(f"not arithmetic: {ast.unparse(node)}")


class Converter(Protocol):
    """A document's text, whatever its kind (a PDF, a web page)."""

    def read(self, path: Path) -> str: ...


class EvidenceToolbox:
    """Read-only tools over the folder a pause names, and a calculator."""

    READ_LIMIT = 100_000
    # characters of a converted source: its opening (the abstract, the introduction) shows what it is; a
    # search finds the rest. Whole papers on every read would cost the stand-in dollars per pause
    SOURCE_LIMIT = 20_000
    HITS = 40  # lines a search returns
    TOOLS: ClassVar[tuple[str, ...]] = ("list_files", "read_file", "search", "calculate")
    PLAIN: ClassVar[tuple[str, ...]] = (".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".py", ".toml")
    CONVERTED: ClassVar[tuple[str, ...]] = (".pdf", ".html", ".htm", ".docx", ".odt", ".rtf", ".epub")
    # earlier versions' copies of the run's files: a search read them all, and gave pandoc the boards'
    # databases to convert, a minute each (ai-in-production, 2026-12-21: the stand-in never answered)
    SKIPPED: ClassVar[tuple[str, ...]] = ("history",)

    def __init__(self, folder: Path, converter: Converter | None = None) -> None:
        self._folder = folder
        self._files = ConfinedFiles(folder)
        # PDFs and pages as text: without it the stand-in read none of a run's PDFs (data-for-ai, 2026-12-17)
        self._converter = converter

    def tools(self) -> Sequence[Callable[..., str]]:
        return [getattr(self, name) for name in self.TOOLS]

    def paths(self) -> list[str]:
        return sorted(
            str(p.relative_to(self._folder))
            for p in self._folder.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and not p.name.startswith(".")
            and p.relative_to(self._folder).parts[0] not in self.SKIPPED
            and p.suffix.lower() in self.PLAIN + self.CONVERTED
        )

    def list_files(self) -> str:
        """List every file you may read (text, and documents such as PDFs and web pages), one path per line,
        relative to the folder."""
        return "\n".join(self.paths())

    def read_file(self, path: str) -> str:
        """Return the text of the file at `path`, relative to the folder; a PDF or a web page as its text, its
        first 20,000 characters (use search for a passage further in)."""
        suffix = Path(path).suffix.lower()
        if suffix not in self.PLAIN + self.CONVERTED or Path(path).parts[:1] == self.SKIPPED[:1]:
            return f"error: {path} is not a document you may read"
        try:
            if self._converter is not None and suffix in self.CONVERTED:
                return self._converter.read(self._files.path(path))[: self.SOURCE_LIMIT]
            return self._files.read(path, self.READ_LIMIT)
        except (OSError, UnicodeDecodeError, UnsafePath, RuntimeError) as error:
            return f"error: {error}"

    def search(self, pattern: str) -> str:
        """Find the lines matching `pattern` (a regular expression, case ignored) in every file, as
        `path:line: text`; use it to find where a passage or a number is before reading the whole file."""
        try:
            found = re.compile(pattern, re.IGNORECASE)
        except re.error as error:
            return f"error: {error}"
        hits: list[str] = []
        for path in self.paths():
            text = self.read_file(path)
            if text.startswith("error:"):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if found.search(line):
                    hits.append(f"{path}:{number}: {line.strip()[:300]}")
                    if len(hits) >= self.HITS:
                        return "\n".join(hits) + "\n(more lines match: narrow the pattern)"
        return "\n".join(hits) or "no line matches"

    def calculate(self, expression: str) -> str:
        """Evaluate arithmetic, with exp, log, log2, log10, sqrt, abs, round, min, max and sum, e.g.
        `exp(1.41) / (2*exp(0.71) + exp(1.41))`; use it to check any number a decision depends on."""
        try:
            return repr(Calculator.evaluate(expression))
        except (ValueError, SyntaxError, ArithmeticError, TypeError) as error:
            return f"error: {error}"


class StandIn:
    """Answers a pause it may answer as the person who owns the run would, from the pause and its evidence."""

    INSTRUCTIONS = (
        "You stand in for the person who owns this run, at a point where the run waits for their decision. "
        "Answer as a careful owner would: approve what meets the criteria, and don't approve what doesn't."
        "\n\nThe pause gives what is asked (title and details), the choices and what each does, the items "
        "you may untick, the criteria a good answer meets, and the evidence: files worth reading first. "
        "Verify "
        "before you decide. Never take a claim in the pause on trust when the files can settle it: read the "
        "passage it is about, search the files for the source it relies on, and recompute any number a "
        "decision depends on with calculate. An item whose claim the evidence shows to be wrong, or that the "
        "criteria say can't be acted on, is unticked; an item the evidence bears out stays ticked.\n\n"
        "Choose exactly one of the pause's choices, by its name. Fill your reply's text only where the pause "
        "has a text of its own, and put there everything you want done beyond the ticked items: a flaw you "
        "found that no item names is fixed only if a line of text asks for it. List what you checked and "
        "what you found, then give your reasons briefly; a person will read them to judge your decision."
    )

    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    async def answer(
        self, goal: str, pause: Pause, folder: Path, converter: Converter | None = None
    ) -> StandInReply:
        """The reply, checked against the pause; raises NotForTheStandIn when the pause stays a person's."""
        if not pause.delegable:
            raise NotForTheStandIn(f"{pause.title!r} is for a person to answer")
        request = StandInRequest(goal=goal, pause=pause)
        toolbox = EvidenceToolbox(folder, converter)
        try:
            reply = await self._worker.run(self.INSTRUCTIONS, request, StandInReply, toolbox)
        except (CutOff, InvalidAnswer):  # broken JSON, by chance or length: asked once more, then a person
            reply = await self._worker.run(self.INSTRUCTIONS, request, StandInReply, toolbox)
        self.check(pause, reply)
        return reply

    @staticmethod
    def check(pause: Pause, reply: StandInReply) -> None:
        names = [c.name for c in pause.choices]
        if reply.choice not in names:
            raise NotForTheStandIn(f"the stand-in chose {reply.choice!r}, not one of {', '.join(names)}")
        wrong = [n for n in reply.untick if not 1 <= n <= len(pause.items)]
        if wrong:
            raise NotForTheStandIn(f"the stand-in unticked item {wrong[0]}, of {len(pause.items)}")
        if reply.text and pause.text is None:
            raise NotForTheStandIn("the stand-in added text where the pause takes none")
