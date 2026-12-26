"""Citation audit: does the cited source support what a document says? (the user and an outside review,
2026-10-18: "citation quality is independently measurable").

Plain code draws a seeded random sample of cited statements from a document's sections, finds each citation's
source part (and, when a page is named, that page with one on either side), and asks a referee model whether
the source supports the statement. Each statement is one line (the documents keep one sentence per line). The
result is a count anyone can check: supported, partly, not supported, and whether a named page holds it.
"""

import math
import random
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Self

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.llm.workers import Prefixed, Worker, WorkerError
from agentswarm.retrieval.passages import Chunker


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Support(StrEnum):
    """How far a source supports a statement that cites it."""

    SUPPORTED = "supported"
    PARTLY = "partly"  # some of the statement is in the source, some isn't, or it overstates
    UNSUPPORTED = "unsupported"


class CitedSource(Frozen):
    name: str
    page: int | None  # the page the statement names, if any
    text: str  # the cited part, or the named page and its neighbours


class CitationRequest(Frozen, Prefixed):
    """The payload a referee receives: the source text a statement cites, and the statement. The source comes
    first: the statements citing the same part share it, so it is cached once (`Prefixed`)."""

    PREFIX: ClassVar[int] = 1

    sources: tuple[CitedSource, ...]
    # passages of the same documents outside the cited parts, where the statement names no page
    elsewhere: tuple[CitedSource, ...] = ()
    statement: str


class Elsewhere:
    """The rest of a long document a statement cites. It is cut into parts for the writers and cited by part,
    but the reader sees one reference for all of it, so what another part says supports the statement too
    (ai-regulation, 2026-12-22: the AI Act in 24 parts, its definition of "intended purpose" judged absent
    because it ended the part before the cited one). Plain code picks the passages sharing the statement's
    rarest words; a statement that names a page is held to that page."""

    PART: ClassVar[re.Pattern[str]] = re.compile(r"-(?:p\d{3}|\d{2,3})$")
    WORD: ClassVar[re.Pattern[str]] = re.compile(r"[^\W_]{2,}|\d")
    K: ClassVar[int] = 5  # passages of about 1,200 characters for each cited document

    @classmethod
    def words(cls, text: str) -> set[str]:
        return set(cls.WORD.findall(text.lower()))

    @classmethod
    def passages(cls, statement: str, sources: Mapping[str, str]) -> tuple[CitedSource, ...]:
        """From `sources` (every part's text by its name), for a statement as the document has it."""
        matches = list(CitationAudit.CITATION.finditer(statement))
        cited = {m.group(1) for m in matches}
        documents = dict.fromkeys(cls.PART.sub("", m.group(1)) for m in matches if not m.group(2))
        wanted = cls.words(CitationAudit.CITATION.sub(" ", statement))
        found: list[CitedSource] = []
        for document in documents:
            others = [
                n
                for n in sources
                if n not in cited and cls.PART.search(n) and cls.PART.sub("", n) == document
            ]
            pieces = [p for n in sorted(others) for p in Chunker().passages(n, sources[n])]
            held = [wanted & cls.words(p.text) for p in pieces]
            rare = {w: math.log(1 + len(pieces) / n) for w in wanted if (n := sum(w in h for h in held))}
            ranked = sorted(range(len(pieces)), key=lambda i: -sum(rare[w] for w in held[i]))
            found += [
                CitedSource(name=pieces[i].source, page=pieces[i].page, text=pieces[i].text)
                for i in ranked[: cls.K]
                if held[i]
            ]
        return tuple(found)


class CitationAnswer(Frozen):
    """Your ruling on one statement: first your reasoning, then the verdict."""

    reason: str = Field(description="what the source says about the statement, quoting it briefly")
    support: Support = Field(description="supported, partly (some of it, or overstated), or unsupported")
    page_right: bool | None = Field(
        default=None, description="when a page is named: whether that page holds the support"
    )


class Audited(Frozen):
    file: str
    statement: str
    support: Support | None  # None: no ruling (the call failed)
    page_right: bool | None
    reason: str


class AuditRecord(Frozen):
    """What the last audit saw, kept beside the board: every cited statement of that version, and the rulings
    made so far. The next audit rules only on what changed (docs/design/outer-loop.md: the same twenty
    unchanged statements, ruled on twice, came out 80% and then 75%, 2026-12-21)."""

    NAME: ClassVar[str] = "audit.json"

    statements: tuple[str, ...] = ()
    rulings: dict[str, Support] = {}
    reasons: dict[str, str] = {}  # the referee's, for the rulings short of full support

    @classmethod
    def load(cls, folder: Path) -> Self | None:
        path = folder / cls.NAME
        return cls.model_validate_json(path.read_text()) if path.is_file() else None

    def save(self, folder: Path) -> None:
        (folder / self.NAME).write_text(self.model_dump_json(indent=1))

    def after(self, statements: Sequence[str], results: Sequence[Audited]) -> "AuditRecord":
        """The record of a new version: its statements, and the rulings known with the new ones added."""
        ruled = {r.statement: r.support for r in results if r.support is not None}
        short = {r.statement: r.reason for r in results if r.support in (Support.PARTLY, Support.UNSUPPORTED)}
        return AuditRecord(
            statements=tuple(statements),
            rulings={**self.rulings, **ruled},
            reasons={**self.reasons, **short},
        )

    def lacking(self) -> tuple[tuple[str, Support, str], ...]:
        """This version's statements ruled short of full support, each with its ruling and the reason."""
        return tuple(
            (s, self.rulings[s], self.reasons.get(s, ""))
            for s in self.statements
            if self.rulings.get(s, Support.SUPPORTED) is not Support.SUPPORTED
        )


class Side(Frozen):
    """The statements on one side of a change (the new ones, or those they replaced), and the rulings on a
    sample of them."""

    size: int
    rulings: tuple[Support | None, ...]

    def count(self, support: Support | None) -> int:
        return sum(r is support for r in self.rulings)

    @property
    def lacking(self) -> float:
        """How many of the side's statements lack full support, estimated from the sample."""
        ruled = len(self.rulings) - self.count(None)
        return self.size * (1 - self.count(Support.SUPPORTED) / ruled) if ruled else 0.0

    @property
    def variance(self) -> float:
        """Of that estimate, from the sampling: none when every statement was ruled on."""
        ruled = len(self.rulings) - self.count(None)
        if not ruled:
            return 0.0
        held = (self.count(Support.SUPPORTED) + 1) / (ruled + 2)  # never quite 0 or 1 from a few rulings
        return self.size * (self.size - ruled) * held * (1 - held) / ruled


class Change(Frozen):
    """What a round of changes did to a document's cited statements."""

    before: int  # cited statements, before and after
    after: int
    added: Side
    replaced: Side

    def share(self, earlier: float) -> float:
        """The share fully supported now, given the share before: moved only by the statements that changed.
        With a side none of whose statements could be ruled on, nothing is known, and the share stays. What
        the replaced ones lacked comes off what was lacking before, never off the new ones: 18 of 20 new
        statements held up and the page said 100% (self-driving-cars, 2026-12-26)."""
        if any(side.size and side.count(None) == len(side.rulings) for side in (self.added, self.replaced)):
            return earlier
        kept = max(self.before * (1 - earlier) - self.replaced.lacking, 0.0)
        lacking = kept + self.added.lacking
        return 1 - min(lacking / self.after, 1.0) if self.after else 0.0

    @property
    def error(self) -> float:
        """The standard error of the move in the share, from ruling on samples of the changed statements."""
        spread = math.sqrt(self.added.variance + self.replaced.variance)
        return spread / self.after if self.after else 0.0


class CitationAudit:
    INSTRUCTIONS = """\
You check one statement of a document against the source text it cites. Decide from the source alone whether
it supports the statement: supported (it says this), partly (it says some of it, or something weaker or
narrower than the statement claims), or unsupported (it doesn't say this, or says otherwise). `elsewhere`,
when given, holds passages from other parts of the same documents: what they say counts as what the source
says. A source taken from a PDF is plain text: its formulas may have lost or moved a root sign, an exponent,
an index or a fraction line, so a formula that differs from it only by one of these is not wrong. Where the
statement names a page, also say whether that page holds the support. Quote the source briefly in your
reason."""

    CITATION: ClassVar[re.Pattern[str]] = re.compile(r"\[@([^\],\s]+)(?:,\s*page\s+(\d+))?[^\]]*\]")
    PART_LIMIT = 40_000  # characters of a cited part given whole

    def __init__(self, level: Path, worker: Worker) -> None:
        self._level = level  # a level's plain folder: sections/, sources/
        self._worker = worker

    def statements(self) -> list[tuple[str, str]]:
        return self.cited(self._level)

    @classmethod
    def cited(cls, level: Path) -> list[tuple[str, str]]:
        """(file, line) for every line of the sections that cites a source."""
        found: list[tuple[str, str]] = []
        for path in sorted((level / "sections").glob("*.md")):
            for line in path.read_text().splitlines():
                if cls.CITATION.search(line) and not line.startswith("#"):
                    found.append((path.name, line.strip()))
        return found

    def sample(self, size: int, seed: int) -> list[tuple[str, str]]:
        found = self.statements()
        return random.Random(seed).sample(found, min(size, len(found)))

    def sources(self, statement: str) -> tuple[CitedSource, ...]:
        cited: list[CitedSource] = []
        for match in self.CITATION.finditer(statement):
            name, page = match.group(1), int(match.group(2)) if match.group(2) else None
            path = self._level / "sources" / f"{name}.md"
            if not path.is_file():
                cited.append(CitedSource(name=name, page=page, text="(no such source)"))
                continue
            text = path.read_text()
            cited.append(CitedSource(name=name, page=page, text=self.pages(text, page)))
        return tuple(cited)

    @classmethod
    def pages(cls, text: str, page: int | None) -> str:
        """The named page and one on either side, when the part marks its pages; else the part (bounded)."""
        if page is not None:
            marked = re.split(r"(?m)^\[page (\d+)\]$", text)
            numbered = {int(marked[i]): marked[i + 1] for i in range(1, len(marked) - 1, 2)}
            near = [f"[page {p}]{numbered[p]}" for p in (page - 1, page, page + 1) if p in numbered]
            if near:
                return "\n".join(near)
        return text[: cls.PART_LIMIT]

    async def audit(self, statements: Sequence[tuple[str, str]]) -> list[Audited]:
        results: list[Audited] = []
        parts = {p.stem: p.read_text() for p in sorted((self._level / "sources").glob("*.md"))}
        for file, statement in statements:
            request = CitationRequest(
                statement=statement,
                sources=self.sources(statement),
                elsewhere=Elsewhere.passages(statement, parts),
            )
            try:
                answer = await self._worker.run(self.INSTRUCTIONS, request, CitationAnswer)
            except WorkerError as error:
                results.append(
                    Audited(file=file, statement=statement, support=None, page_right=None, reason=str(error))
                )
                continue
            results.append(
                Audited(
                    file=file,
                    statement=statement,
                    support=answer.support,
                    page_right=answer.page_right,
                    reason=answer.reason,
                )
            )
        return results

    async def change(self, record: AuditRecord, size: int, seed: int) -> tuple[Change, AuditRecord]:
        """The statements new since the record and those they replaced, a sample of each side ruled on; a
        statement ruled on before keeps its ruling."""
        before, now = list(dict.fromkeys(record.statements)), dict[str, str]()
        for file, statement in self.statements():
            now.setdefault(statement, file)
        draw = random.Random(seed)
        gone = [s for s in before if s not in now]
        new = [s for s in now if s not in set(before)]
        samples = [draw.sample(side, min(size, len(side))) for side in (new, gone)]
        unknown = [(now.get(s, ""), s) for sample in samples for s in sample if s not in record.rulings]
        updated = record.after(tuple(now), await self.audit(unknown))
        added, replaced = (
            Side(size=len(side), rulings=tuple(updated.rulings.get(s) for s in sample))
            for side, sample in zip((new, gone), samples, strict=True)
        )
        return Change(before=len(before), after=len(now), added=added, replaced=replaced), updated

    @staticmethod
    def render(results: Sequence[Audited]) -> str:
        counts = {s: sum(r.support is s for r in results) for s in Support}
        paged = [r for r in results if r.page_right is not None]
        lines = [
            f"{len(results)} statements: {counts[Support.SUPPORTED]} supported, "
            f"{counts[Support.PARTLY]} partly, {counts[Support.UNSUPPORTED]} unsupported, "
            f"{sum(r.support is None for r in results)} not ruled"
            + (
                f"; named page right {sum(bool(r.page_right) for r in paged)} of {len(paged)}"
                if paged
                else ""
            )
        ]
        for r in results:
            mark = r.support.value if r.support is not None else "no ruling"
            lines.append(f"- [{mark}] {r.file}: {r.statement[:140]}")
            if r.support is not Support.SUPPORTED:
                lines.append(f"    {r.reason[:240]}")
        return "\n".join(lines)
