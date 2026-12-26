"""What a round of changes needs that no source of the document holds: a finding that something is missing, or
an instruction to add something, brings its own search (goal 16, work set off by change; the user, 2026-12-25:
"If a review shows too little content, then we should add content, including new refs if necessary"). Until
then the writers could only change text: the numerical-computing chapter's red team showed round after round
that rounding error in long sums was missing, and each time the finding was unticked, no source covering it.
"""

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.llm.workers import Worker


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MaterialRequest(Frozen):
    """The payload the planner receives: the changes about to be made, and what the document is made from."""

    topic: str
    reader: str
    changes: tuple[str, ...]  # numbered from 1, in this order
    sections: tuple[str, ...]  # the document's section titles
    sources: tuple[str, ...]  # the titles of the sources the writers have
    sought: tuple[str, ...]  # what earlier rounds searched for without finding a source
    document: str


class Need(Frozen):
    """Material the document lacks for the changes."""

    sections: list[str] = Field(
        description="the titles of the sections it belongs in, word for word from the list: usually one, "
        "more only where each has to state something from it"
    )
    changes: list[int] = Field(description="the numbers of the changes that need it")
    lacks: str = Field(description="what the document must say that no source covers, in one sentence")
    searches: list[str] = Field(
        description="one to four searches: a few keywords, or the exact title of a work you are sure exists"
    )


class MaterialPlan(Frozen):
    """What to search for before the changes are made. An empty list is a valid answer, and the usual one."""

    needs: list[Need]


class MaterialPlanner:
    MOST = (
        6  # needs searched for in a round, each on its own; at three, two of five the user asked for fell out
    )
    SEARCHES = 4

    INSTRUCTIONS = """\
A document written from sources is about to be changed as listed. Its writers may state only what their
sources say. Say which changes need facts, methods or results that none of the sources listed covers, so that
they are searched for first.

Most changes need nothing: correcting, cutting, rewording, moving or explaining what is there, a worked
example made from what the sources say, or a statement its source doesn't support, which is brought back to
what the source says. A change needs material when the document leaves out, or treats too thinly, something
the change asks to be covered, and judging by their titles and by what the document takes from them the
sources don't hold it. Don't ask again for what was sought before without success.

Give one need for each thing missing, with the sections it belongs in, at most six, the most important
first; two changes about different things are two needs. Search ranks by matching words, so write keywords
narrower than the topic; prefer the primary source: the original paper, the standard work, the
organization's own documentation."""

    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    async def plan(self, request: MaterialRequest) -> tuple[Need, ...]:
        """The needs that can be acted on: about a change that was listed, in a section that exists."""
        answer = await self._worker.run(self.INSTRUCTIONS, request, MaterialPlan)
        needs: list[Need] = []
        for need in answer.needs:
            changes = [n for n in need.changes if 1 <= n <= len(request.changes)]
            searches = self.lines(need.searches)
            sections = [s for s in dict.fromkeys(need.sections) if s in request.sections]
            if changes and searches and sections:
                kept = {"changes": changes, "searches": searches, "sections": sections}
                needs.append(need.model_copy(update=kept))
        return tuple(needs[: self.MOST])

    @classmethod
    def lines(cls, searches: Sequence[str]) -> list[str]:
        return list(dict.fromkeys(" ".join(s.split()) for s in searches if s.strip()))[: cls.SEARCHES]
