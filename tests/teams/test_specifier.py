from pathlib import Path

from pydantic import BaseModel

from agentswarm.board.artifacts import ArtifactFactory
from agentswarm.core.config import BriefConfig, SpecifyConfig
from agentswarm.core.domain import Reference, Resumed, Specified
from agentswarm.llm.workers import FakeWorker, Step, Toolbox
from agentswarm.teams.documents import Writer
from agentswarm.teams.specifier import (
    AnswerRequest,
    BriefDraft,
    Briefer,
    BriefRequest,
    OpenQuestion,
    OutlinePart,
    ReviseRequest,
    SpecDraft,
    Specifier,
    SpecPart,
    UserAnswer,
)
from tests.support.harness import Harness

REFERENCE = "Greetings. hello(name) returns 'Hello, ' followed by the name and '!'. Names may be empty.\n"


def draft(*questions: OpenQuestion) -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        return SpecDraft(
            title="Greeter",
            sections=(SpecPart(title="Interface", text="hello(name) returns a greeting, e.g. 'Hi, Ada'."),),
            questions=questions,
        )

    return step


def revised(toolbox: Toolbox | None) -> BaseModel:
    return SpecDraft(
        title="Greeter",
        sections=(SpecPart(title="Interface", text="hello('Ada') returns 'Hello, Ada!'."),),
    )


def reply(answer: str, quote: str) -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        return UserAnswer(answer=answer, quote=quote)

    return step


FORM = OpenQuestion(question="What exactly does the greeting say?", default="'Hi, <name>'")
EMPTY = OpenQuestion(question="Are empty names allowed?", default="no: ValueError")


class Draft:
    def __init__(
        self, tmp_path: Path, specifier: list[Step[BaseModel]], user: list[Step[BaseModel]] | None
    ) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.h = Harness(tmp_path)
        self.worker = FakeWorker(specifier)
        self.user = FakeWorker(user) if user is not None else None
        config = SpecifyConfig(
            goal="a greeter",
            model="spec",
            answerer="user" if user is not None else None,
            reference=Path("ref.txt") if user is not None else None,
        )
        self.specifier = Specifier(
            config,
            Harness.NORTH_STAR,
            self.h.board,
            self.h.repository,
            Harness.LADDER,
            self.worker,
            self.user,
            REFERENCE if user is not None else "",
        )

    def spec(self) -> str:
        level = self.h.repository.checkout_level(Harness.LADDER.base)
        try:
            return level.read("docs/spec.md")
        finally:
            level.remove()


class TestSpecifier:
    async def test_without_a_user_the_draft_and_its_defaults_are_committed_once(self, tmp_path: Path) -> None:
        d = Draft(tmp_path, [draft(FORM)], None)
        assert not d.specifier.done()
        assert await d.specifier.step() == 1
        assert d.specifier.done() and await d.specifier.step() == 0  # drafted once
        spec = d.spec()
        assert spec.startswith("# Greeter\n\n## Interface\n") and "Answer: not specified." in spec
        specified = next(e.event for e in d.h.log.read() if isinstance(e.event, Specified))
        assert (specified.sections, specified.questions, specified.answered) == (1, (FORM.question,), 0)

    async def test_answers_quoted_from_the_reference_revise_the_draft(self, tmp_path: Path) -> None:
        user = [
            reply("'Hello, <name>!'", "returns 'Hello, ' followed by the name and '!'"),
            reply("yes", "names must be nonempty"),  # a quote the reference doesn't hold: a guess
        ]
        d = Draft(tmp_path, [draft(FORM, EMPTY), revised], user)
        await d.specifier.step()
        asked = d.user.calls[0][1] if d.user is not None else None
        assert isinstance(asked, AnswerRequest) and "Names may be empty" in asked.reference
        revision = d.worker.calls[1][1]
        assert isinstance(revision, ReviseRequest)
        assert [a.answer for a in revision.answers] == ["'Hello, <name>!'", "not specified"]
        assert "hello('Ada') returns 'Hello, Ada!'" in d.spec()
        specified = next(e.event for e in d.h.log.read() if isinstance(e.event, Specified))
        assert specified.answered == 1


def brief(toolbox: Toolbox | None) -> BaseModel:
    return BriefDraft(
        title="Q3 for managers",
        audience="managers",
        purpose="decide the budget",
        style="plain",
        sections=(
            OutlinePart(title="Revenue", covers="the numbers", sources=("q3",), words=300),
            OutlinePart(title="Hiring plan", covers="who and when", sources=("plan",), words=200),
        ),
    )


class TestBriefer:
    async def test_the_brief_comes_first_then_a_pause_then_a_task_per_section(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        level = h.repository.checkout_level(Harness.LADDER.base)
        level.write("sources/q3.md", "# Q3 Report\n\nRevenue rose 4%.\n")
        level.write("sources/plan.md", "# Plan\n\nHire two engineers.\n")
        level.commit("sources")
        level.remove()
        worker = FakeWorker([brief])
        briefer = Briefer(
            BriefConfig(goal="A summary for managers.", model="planner", words=500),
            h.board,
            h.repository,
            Harness.LADDER,
            ArtifactFactory(h.board, Harness.LADDER),
            worker,
        )
        assert await briefer.step() == 1 and not briefer.done()
        request = worker.calls[0][1]
        assert isinstance(request, BriefRequest) and [s.name for s in request.sources] == ["plan", "q3"]
        assert h.board.current().paused  # the user reads the brief first
        assert await briefer.step() == 0
        level = h.repository.checkout_level(Harness.LADDER.base)
        text = level.read("docs/brief.md")
        level.remove()
        assert "## Audience\n\nmanagers" in text and "About 500 words in all." in text
        h.board.append([Resumed(reason="read it")])
        assert await briefer.step() == 1 and briefer.done()
        tasks = [a.task for a in h.board.current().artifacts()]
        assert tasks[0].startswith('Write sections/01-revenue.md, the section "Revenue"')
        assert "sources/plan.md" in tasks[1] and "At most 173 words" in tasks[1]  # shares fitted to the cap

    def test_the_shares_fit_the_cap_even_when_every_section_runs_long(self) -> None:
        draft = brief(None)
        assert isinstance(draft, BriefDraft)
        fitted = Briefer.fitted(draft, 500)
        assert [p.words for p in fitted.sections] == [260, 173]
        assert sum(p.words for p in fitted.sections) * Writer.OVER <= 500
        assert Briefer.fitted(draft, 1000) == draft  # room enough: unchanged

    def test_a_given_reference_replaces_the_drafted_one_for_its_document(self) -> None:
        def ref(document: str, year: str) -> Reference:
            return Reference(document=document, authors="A", title="T", year=year, short=f"A, {year}")

        merged = Briefer.merged(
            [ref("r1", "2026"), ref("q3", "2024")], [ref("r1", "2025"), ref("new", "2020")]
        )
        assert [(r.document, r.year) for r in merged] == [("r1", "2025"), ("q3", "2024"), ("new", "2020")]
        assert Briefer.given("") == ()
        # a model's slip in the name ("_" for "-") still gives way to the record
        typo = Briefer.merged([ref("splunk-com-chunking_t", "")], [ref("splunk-com-chunking-t", "2026")])
        assert [(r.document, r.year) for r in typo] == [("splunk-com-chunking-t", "2026")]

    def test_a_document_named_by_its_part_or_past_its_cut_name_is_listed_once(self) -> None:
        def ref(document: str, year: str) -> Reference:
            return Reference(document=document, authors="A", title="T", year=year, short=f"A, {year}")

        # ai-regulation-2: Model Cards twice, by its record and by the briefer's reading of its first part
        given = [ref("mitchell-cards", "2018"), ref("ftc-gov-crackdow", "n.d."), ref("eur-lex-e", "2024")]
        sources = [
            "mitchell-cards-p001",
            "mitchell-cards-p012",
            "ftc-gov-crackdow",
            "eur-lex-e",
            "eur-lex-e-2",
        ]
        sources += ["memo-01", "memo-02", "opinion-28", "opinion-29"]
        drafted = [
            ref("mitchell-cards-p001", "2019"),
            ref("mitchell-cards-p012", "2019"),
            ref("ftc-gov-crackdown", "2024"),
            ref("eur-lex-e-2", "2026"),  # a source of its own that no record describes
            ref("memo-01", "2020"),
            ref("memo-02", "2020"),
            ref("opinion-28", "2021"),
            ref("opinion-29", "2022"),
        ]
        merged = Briefer.merged(drafted, given, sources)
        assert [(r.document, r.year) for r in merged] == [
            ("mitchell-cards", "2018"),
            ("ftc-gov-crackdow", "n.d."),
            ("eur-lex-e-2", "2026"),
            ("memo-01", "2020"),
            ("opinion-28", "2021"),
            ("opinion-29", "2022"),
            ("eur-lex-e", "2024"),
        ]

    def test_a_documents_first_part_shows_its_title_page(self) -> None:
        text = "# Paper, pages 1-12\n\n" + " ".join(f"w{n}" for n in range(400))
        assert len(Briefer.summary("paper-p001", text).opening.split()) == Briefer.TITLE_PAGE
        assert len(Briefer.summary("paper-p013", text).opening.split()) == Briefer.OPENING
        assert len(Briefer.summary("memo", text).opening.split()) == Briefer.TITLE_PAGE  # a whole document
