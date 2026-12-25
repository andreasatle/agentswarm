# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportMissingTypeStubs=false
# pyright: reportArgumentType=false
import asyncio
import sqlite3
from pathlib import Path

import pytest
from langgraph.graph import END, START, StateGraph

from agentswarm.control.stand_in import Pause, StandInReply
from agentswarm.evaluation.citations import AuditRecord, CitationAudit, Support
from agentswarm.evaluation.papers import Candidate, Found, ReadingFolder
from agentswarm.evaluation.redteam import Finding, FlawKind, RedTeamReport
from agentswarm.llm.workers import WorkerError
from agentswarm.pipeline.graph import DocumentPipeline
from agentswarm.pipeline.policy import Policy
from agentswarm.pipeline.run import (
    Answer,
    AuditResult,
    Choice,
    DocumentRun,
    Material,
    Question,
    Revision,
    RunRequest,
    Stage,
    Working,
)
from agentswarm.pipeline.stages import ProjectStage, Stages, StandInLeft, Written


class Ledger:
    def __init__(self) -> None:
        self.usd = 0.0

    def spent(self, run: DocumentRun) -> float:
        return self.usd


class FakeSources:
    def __init__(self, ledger: Ledger) -> None:
        self._ledger = ledger
        self.calls = 0
        self.asked: list[tuple[tuple[str, ...], str]] = []
        self.material: tuple[Material, ...] = ()  # what the next round of changes turns out to need

    def scope(self, run: DocumentRun, policy: Policy) -> tuple[str, ...]:
        self._ledger.usd += 0.01
        return ("How does sleep consolidate memory?", "What does a nap do?", "Who studied it first?")

    def find(self, run: DocumentRun, policy: Policy) -> str:
        self.calls += 1
        self._ledger.usd += 0.05
        run.sources.mkdir(parents=True, exist_ok=True)
        (run.sources / "a-paper.txt").write_text("A paper.")
        return "1. A paper"

    def more(self, run: DocumentRun, policy: Policy, asked: tuple[str, ...], by: str) -> str:
        self.asked.append((asked, by))
        self._ledger.usd += 0.05
        (run.sources / f"found-{len(self.asked)}.txt").write_text("Another paper.")
        return f"1. A paper\n2. Found for {by}: {'; '.join(asked)}"

    def gather(self, run: DocumentRun, policy: Policy, revision: Revision, by: str) -> Revision:
        if self.material:
            self._ledger.usd += 0.2
        return revision.model_copy(update={"material": self.material})


class NestedSources(FakeSources):
    """Runs a LangGraph graph of its own, asynchronously, as a model call does (a LangChain agent runs on
    LangGraph): the first real run failed there, its agent borrowing the pipeline's checkpointer."""

    def find(self, run: DocumentRun, policy: Policy) -> str:
        graph = StateGraph(dict[str, int])
        graph.add_node("one", lambda state: {"n": 1})
        graph.add_edge(START, "one")
        graph.add_edge("one", END)
        result = asyncio.run(graph.compile().ainvoke({"n": 0}))
        assert result == {"n": 1}
        return super().find(run, policy)


class FlakySources(FakeSources):
    """Fails the first time, as a provider outage or a bug would."""

    def find(self, run: DocumentRun, policy: Policy) -> str:
        if self.calls == 0:
            self.calls += 1
            raise RuntimeError("the provider answered 503")
        return super().find(run, policy)


class ListingSources(FakeSources):
    """Finds one paper it can't download, with its reading list, as the real finder does."""

    def find(self, run: DocumentRun, policy: Policy) -> str:
        run.sources.mkdir(parents=True, exist_ok=True)
        gone = Candidate(id="W7", title="Gone", authors=("A. Author",), year=2024, abstract="")
        folder = ReadingFolder(topic="t", papers=(Found(paper=gone, why="", file=None),))
        folder.save(run.sources)
        return folder.render()


class FakeProject:
    """Writes, fails sections as told, and audits with the shares given, one per audit."""

    def __init__(
        self, ledger: Ledger, shares: list[int], failures: int = 0, empty: bool = False, held: int = 0
    ) -> None:
        self._held = held  # writes a limit cuts short
        self._ledger = ledger
        self._empty = empty  # writes leave no sections, as the first real run's assembly did
        self._shares = shares  # fully supported of 20, per audit
        self._failures = failures  # writes that leave a failed section
        self.writes = 0
        self.reviews = 0
        self.settled: list[Choice] = []
        self.flaws: list[Finding] = []  # what the red team finds at each look
        self.attacks = 0
        self.revisions: list[Revision] = []
        self.broken = False  # the red team's model fails
        self.error = 0.0  # the audits' standard error
        self.lacking: tuple[Finding, ...] = ()  # the statements an audit rules short of support

    def write(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written:
        self.writes += 1
        self._ledger.usd += 0.25
        failed = ("a-0003: cites no source",) if self.writes <= self._failures else ()
        if self._empty:
            return Written(document=None, sections=0, failed=())
        if self.writes <= self._held:
            limit = "a model call won't fit the machine-wide limit: $4.84 of $5.00 spent today"
            return Written(document=run.folder / "document.md", sections=9, failed=(), held=limit)
        return Written(document=run.folder / "document.md", sections=10, failed=failed)

    def settle(self, run: DocumentRun, choice: Choice) -> None:
        self.settled.append(choice)

    def audit(self, run: DocumentRun, policy: Policy) -> AuditResult:
        self._ledger.usd += 0.07
        supported = self._shares.pop(0)
        if supported < 0:  # no cited statement found
            return AuditResult(supported=0, partly=0, unsupported=0, unruled=0)
        moved = supported / 20 if run.revisions else None  # after a round, of the changed statements only
        return AuditResult(
            supported=supported,
            partly=20 - supported,
            unsupported=0,
            unruled=0,
            moved=moved,
            error=self.error,
            lacking=self.lacking,
        )

    def review(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written:
        self.reviews += 1
        self._ledger.usd += 1.5
        return Written(document=run.folder / "document.md", sections=10, failed=())

    def attack(self, run: DocumentRun, policy: Policy) -> RedTeamReport:
        self.attacks += 1
        self._ledger.usd += 0.04
        if self.broken:
            raise WorkerError("the provider answered 503")
        return RedTeamReport(shown=tuple(self.flaws), unshown=())

    def revise(self, run: DocumentRun, policy: Policy, budget_left: float, revision: Revision) -> Written:
        self.revisions.append(revision)
        self._ledger.usd += 0.3
        self.flaws = []  # fixed
        return Written(
            document=run.folder / "document.md", sections=10, failed=(), unplaced=("References: a flaw",)
        )


class FakePage:
    def publish(self, run: DocumentRun, policy: Policy) -> Path:
        return run.folder / "page.html"


class FakeStandIn:
    """Answers each pause it is handed from a script, by the pause's title; records what it was given."""

    model = "fake:stand-in"

    def __init__(self, script: dict[str, StandInReply | list[StandInReply]]) -> None:
        self._script = script  # a list: answered in turn, the last one again once they run out
        self.pauses: list[Pause] = []

    def answer(self, run: DocumentRun, pause: Pause) -> StandInReply:
        self.pauses.append(pause)
        reply = self._script[pause.title]
        if isinstance(reply, list):
            return reply.pop(0) if len(reply) > 1 else reply[0]
        return reply


def pipeline(
    project: FakeProject,
    ledger: Ledger,
    sources: FakeSources | None = None,
    stand_in: FakeStandIn | None = None,
) -> DocumentPipeline:
    stages = Stages(sources or FakeSources(ledger), project, project, FakePage(), ledger, stand_in)
    return DocumentPipeline(stages, Policy.load(), sqlite3.connect(":memory:", check_same_thread=False))


def begin(runs: DocumentPipeline, request: RunRequest, folder: Path) -> DocumentRun:
    """Started, with its questions approved as planned: on to the sources."""
    runs.start(request, folder)
    return runs.answer(request.name, Answer(choice=Choice.YES))


def request(budget: float = 3.0, stand_in: bool = False) -> RunRequest:
    return RunRequest(
        name="sleep", topic="sleep and memory", reader="a curious adult", budget=budget, stand_in=stand_in
    )


def approve(reasons: str = "fine", untick: tuple[int, ...] = ()) -> StandInReply:
    return StandInReply(checks=("read it",), choice="yes", untick=untick, text=(), reasons=reasons)


class TestSearchForMore:
    """At the sources pause, a person or the stand-in names what is missing; the run searches for it and asks
    again (2026-12-17: Claude had added such sources by hand)."""

    def test_the_users_searches_are_run_and_the_sources_asked_again(self, tmp_path: Path) -> None:
        ledger = Ledger()
        sources = FakeSources(ledger)
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, sources)
        begin(runs, request(), tmp_path)
        question = runs.waiting("sleep")
        assert question is not None and Choice.SEARCH in question.choices and question.searches
        run = runs.answer(
            "sleep", Answer(choice=Choice.SEARCH, add=("nap  studies", " ", "Sleep and Memory"))
        )
        assert sources.asked == [(("nap studies", "Sleep and Memory"), "you")]
        again = runs.waiting("sleep")
        assert again is not None and again.title == "Approve the sources"
        assert "Found for you: nap studies; Sleep and Memory" in again.details
        assert run.searches == 1 and run.asked == () and "searched for 2 more" in run.notes
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHING

    def test_a_search_needs_lines_and_approving_takes_none(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        begin(runs, request(), tmp_path)
        with pytest.raises(ValueError, match="say what to search for"):
            runs.check("sleep", Answer(choice=Choice.SEARCH, add=(" ",)))
        with pytest.raises(ValueError, match="searches go with search"):
            runs.check("sleep", Answer(choice=Choice.YES, add=("naps",)))

    def test_the_search_waits_for_the_budget_like_any_paid_step(self, tmp_path: Path) -> None:
        ledger = Ledger()
        sources = FakeSources(ledger)
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, sources)
        begin(runs, request(budget=0.08), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.SEARCH, add=("naps",)))
        question = runs.waiting("sleep")
        assert question is not None and question.title == "The budget would run out"
        assert run.blocked == "search" and sources.asked == []
        runs.answer("sleep", Answer(choice=Choice.BUDGET, budget=3.0))
        assert sources.asked == [(("naps",), "you")]

    def test_the_stand_in_may_search_twice_then_must_decide(self, tmp_path: Path) -> None:
        ledger = Ledger()
        sources = FakeSources(ledger)
        search = StandInReply(checks=("read 2 sources",), choice="search", text=("naps",), reasons="a gap")
        stand_in = FakeStandIn(
            {
                "Approve the questions": approve(),
                "Approve the sources": [search, search, approve()],
                "Approve publishing": approve(),
            }
        )
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, sources, stand_in)
        run = runs.start(request(stand_in=True), tmp_path)
        assert run.stage is Stage.PUBLISHED
        assert sources.asked == [(("naps",), "the stand-in"), (("naps",), "the stand-in")]
        offered = [[c.name for c in p.choices] for p in stand_in.pauses if p.title == "Approve the sources"]
        assert offered == [["yes", "search", "stop"], ["yes", "search", "stop"], ["yes", "stop"]]
        first = next(p for p in stand_in.pauses if p.title == "Approve the sources")
        assert first.text is not None and "exact title" in first.text


class TestStandInRuns:
    def test_a_run_started_with_the_stand_in_finishes_without_the_user(self, tmp_path: Path) -> None:
        ledger = Ledger()
        stand_in = FakeStandIn(
            {
                "Approve the questions": approve(untick=(2,)),
                "Approve the sources": approve(),
                "Approve publishing": approve("no finding is left"),
            }
        )
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, stand_in=stand_in)
        run = runs.start(request(stand_in=True), tmp_path)
        assert run.stage is Stage.PUBLISHED and runs.waiting("sleep") is None
        assert len(run.questions) == 2  # its untick was taken
        assert [p.title for p in stand_in.pauses] == [
            "Approve the questions",
            "Approve the sources",
            "Approve publishing",
        ]
        assert all(p.criteria and p.delegable for p in stand_in.pauses)
        assert "the stand-in answered yes" in run.notes
        last = runs.history("sleep")[-2].answer
        assert last is not None and last.by == "fake:stand-in" and last.reasons == "no finding is left"

    def test_without_the_setting_the_run_waits_for_the_user(self, tmp_path: Path) -> None:
        ledger = Ledger()
        stand_in = FakeStandIn({})
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, stand_in=stand_in)
        runs.start(request(), tmp_path)
        assert runs.waiting("sleep") is not None and stand_in.pauses == []

    def test_the_budget_stays_the_users(self, tmp_path: Path) -> None:
        ledger = Ledger()
        stand_in = FakeStandIn({"Approve the questions": approve(), "Approve the sources": approve()})
        runs = pipeline(FakeProject(ledger, shares=[12, 17]), ledger, stand_in=stand_in)
        runs.start(request(budget=0.6, stand_in=True), tmp_path)
        question = runs.waiting("sleep")
        assert question is not None and question.title == "The budget would run out"
        assert not question.delegable and len(stand_in.pauses) == 2
        with pytest.raises(ValueError, match="a person's"):
            Question(title="t", details="d", choices=(Choice.BUDGET, Choice.STOP), delegable=True)

    def test_an_answer_the_run_cant_take_leaves_the_pause_to_the_user(self, tmp_path: Path) -> None:
        ledger = Ledger()
        stand_in = FakeStandIn({"Approve the questions": approve(untick=(1, 2, 3))})  # leaves nothing
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, stand_in=stand_in)
        with pytest.raises(StandInLeft, match="nothing to write"):
            runs.start(request(stand_in=True), tmp_path)
        question = runs.waiting("sleep")
        assert question is not None and question.title == "Approve the questions"

    def test_an_answer_the_run_refuses_is_asked_for_once_more_with_the_reason(self, tmp_path: Path) -> None:
        wordless = StandInReply(checks=("read it",), choice="search", text=(), reasons="a gap")
        stand_in = FakeStandIn(
            {
                "Approve the questions": approve(),
                "Approve the sources": [wordless, approve()],
                "Approve publishing": approve(),
            }
        )
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, stand_in=stand_in)
        assert runs.start(request(stand_in=True), tmp_path).stage is Stage.PUBLISHED
        first, second = (p for p in stand_in.pauses if p.title == "Approve the sources")
        assert "refused" not in first.details and "refused: say what to search for" in second.details

    def test_after_two_rounds_of_changes_it_is_no_longer_offered_another(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        begin(runs, request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        question = runs.waiting("sleep")
        assert question is not None and question.title == "Approve publishing"
        assert [c.name for c in runs.pause(run, question).choices] == ["yes", "revise", "stop"]
        offered = [c.name for c in runs.pause(run.model_copy(update={"revisions": 2}), question).choices]
        assert offered == ["yes", "stop"]

    def test_while_the_audit_names_statements_to_fix_it_may_ask_for_four_rounds(self, tmp_path: Path) -> None:
        runs, _ = self.lacking(tmp_path, FakeStandIn({}))
        run, question = runs.run("sleep"), runs.waiting("sleep")
        assert question is not None
        for rounds, more in ((3, True), (4, False)):
            pause = runs.pause(run.model_copy(update={"revisions": rounds}), question)
            assert ("revise" in [c.name for c in pause.choices]) is more
            assert (DocumentPipeline.LAST_ROUND in pause.criteria) is not more

    def test_what_it_leaves_ticked_when_publishing_is_listed_for_the_user(self, tmp_path: Path) -> None:
        runs, answer = self.lacking(tmp_path, FakeStandIn({}))
        run = runs.answer("sleep", answer)
        assert run.stage is Stage.PUBLISHED
        assert [n for n in run.notes if n.startswith("published with")] == [
            'published with this left to fix: B: Partly. ("A claim.")'
        ]

    def test_a_document_with_low_support_is_finished_only_by_the_user(self, tmp_path: Path) -> None:
        revise = StandInReply(checks=("read it",), choice="revise", text=("Shorter.",), reasons="long")
        for script, rounds, asked, why in (
            ([approve("good enough")], 0, 1, "would have answered yes: good enough"),
            ([revise], 2, 2, "no round of changes left"),
        ):
            ledger, folder = Ledger(), tmp_path / str(rounds)
            answers: dict[str, StandInReply | list[StandInReply]] = {
                "Approve the questions": approve(),
                "Approve the sources": approve(),
                "Approve publishing": script,
            }
            stand_in = FakeStandIn(answers)
            project = FakeProject(ledger, shares=[12, 14, 14, 14])  # 70% at every publishing pause
            runs = pipeline(project, ledger, stand_in=stand_in)
            with pytest.raises(StandInLeft, match=why):
                runs.start(request(budget=9, stand_in=True), folder)
            run = runs.run("sleep")
            assert run.revisions == rounds and runs.waiting("sleep") is not None
            assert [p.title for p in stand_in.pauses].count("Approve publishing") == asked

    def lacking(self, tmp_path: Path, stand_in: FakeStandIn) -> tuple[DocumentPipeline, Answer]:
        """A run at its publishing pause with two statements short of support, and a yes unticking one."""
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])
        first = Finding(where="B", evidence="A claim.", flaw="Partly.", fix="Cut.", kind=FlawKind.REVISE)
        project.lacking = (first, first.model_copy(update={"evidence": "Another."}))
        runs = pipeline(project, ledger, stand_in=stand_in)
        begin(runs, request(), tmp_path)
        runs.answer("sleep", Answer(choice=Choice.YES))
        return runs, Answer(choice=Choice.YES, drop=(2,), by=stand_in.model)


class TestDocumentPipeline:
    def test_a_run_pauses_for_the_sources_and_the_publishing_and_reviews_by_the_policy(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])  # 60% supported, then 85% after one review
        runs = pipeline(project, ledger)
        run = begin(runs, request(), tmp_path)
        assert run.stage is Stage.SOURCES and project.writes == 0  # nothing written before the approval
        question = runs.waiting("sleep")
        assert (
            question is not None
            and question.title == "Approve the sources"
            and "1. A paper" in question.details
        )
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHING and project.writes == 1 and project.reviews == 1
        assert [a.supported for a in run.audits] == [12, 17] and run.reviews == 1
        question = runs.waiting("sleep")
        assert question is not None and "17 of 20" in question.details
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHED and run.page == tmp_path / "page.html"
        assert runs.waiting("sleep") is None and runs.runs() == ["sleep"]
        later = RunRequest(name="awake", topic="awake", reader="r", budget=3.0)
        runs.start(later, tmp_path / "awake")  # by its latest step, not by name: "awake" is newer
        assert runs.runs() == ["sleep", "awake"]

    def test_a_title_is_given_only_when_publishing_and_noted(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        begin(runs, request(), tmp_path)
        with pytest.raises(ValueError, match="only when publishing"):
            runs.answer("sleep", Answer(choice=Choice.YES, title="Sleep"))
        runs.answer("sleep", Answer(choice=Choice.YES))
        (tmp_path / "document.md").write_text("# Sleep and memory: a long title\n\nText.\n")
        with pytest.raises(ValueError, match="one line"):
            runs.answer("sleep", Answer(choice=Choice.YES, title="Two\nlines"))
        with pytest.raises(ValueError, match="only when publishing"):
            runs.answer("sleep", Answer(choice=Choice.REVISE, title="Sleep"))
        run = runs.answer("sleep", Answer(choice=Choice.YES, title="Sleep and memory"))
        assert run.title == "Sleep and memory" and "title set by you: Sleep and memory" in run.notes

    def test_the_questions_are_approved_before_anything_is_searched_and_bind_the_search(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        sources = FakeSources(ledger)
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, sources)
        run = runs.start(request(), tmp_path)
        question = runs.waiting("sleep")
        assert run.stage is Stage.SCOPE and sources.calls == 0  # nothing searched yet
        assert question is not None and question.title == "Approve the questions"
        assert question.items == run.questions and "2. What does a nap do?" in question.details
        assert "--drop" in runs.report("sleep")
        run = runs.answer("sleep", Answer(choice=Choice.YES, drop=(2,)))
        assert run.questions == ("How does sleep consolidate memory?", "Who studied it first?")
        assert sources.calls == 1 and run.stage is Stage.SOURCES

    def test_leaving_out_a_question_that_isnt_there_or_every_question_is_refused(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        runs.start(request(), tmp_path)
        with pytest.raises(ValueError, match="no question numbered 4"):
            runs.answer("sleep", Answer(choice=Choice.YES, drop=(4,)))
        with pytest.raises(ValueError, match="nothing to write"):
            runs.answer("sleep", Answer(choice=Choice.YES, drop=(1, 2, 3)))
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        with pytest.raises(ValueError, match="nothing to leave out"):
            runs.answer("sleep", Answer(choice=Choice.YES, drop=(1,)))
        assert run.stage is Stage.SOURCES

    def test_the_users_own_questions_are_added_to_those_kept(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        runs.start(request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.YES, drop=(1, 2, 3), add=("  Why do  we dream? ",)))
        assert run.questions == ("Why do we dream?",) and "your questions added: 1" in run.notes
        with pytest.raises(ValueError, match="searches go with search"):  # at the sources
            runs.answer("sleep", Answer(choice=Choice.YES, add=("Another?",)))

    def test_stopping_at_the_questions_spends_nothing_on_the_search(self, tmp_path: Path) -> None:
        ledger = Ledger()
        sources = FakeSources(ledger)
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, sources)
        runs.start(request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.STOP))
        assert run.stage is Stage.STOPPED and sources.calls == 0 and ledger.usd == pytest.approx(0.01)

    def test_a_document_whose_citations_hold_up_is_still_reviewed_once_for_its_reader(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])  # 95%: before 2026-11-13 it skipped all review
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHING and project.reviews == 1 and run.reviews == 1

    def test_failed_sections_wait_for_the_users_choice(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19], failures=1)
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        runs.answer("sleep", Answer(choice=Choice.YES))
        question = runs.waiting("sleep")
        assert (
            question is not None
            and "cites no source" in question.details
            and Choice.ACCEPT in question.choices
        )
        run = runs.answer("sleep", Answer(choice=Choice.ACCEPT))
        assert project.settled == [Choice.ACCEPT] and project.writes == 2 and run.stage is Stage.PUBLISHING

    def test_a_stage_the_budget_wont_fit_pauses_until_it_is_raised(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])
        runs = pipeline(project, ledger)
        begin(runs, request(budget=0.6), tmp_path)
        runs.answer("sleep", Answer(choice=Choice.YES))  # writes and audits (0.37), then the review won't fit
        question = runs.waiting("sleep")
        assert (
            question is not None
            and question.title == "The budget would run out"
            and "review" in question.details
        )
        assert project.reviews == 0
        run = runs.answer("sleep", Answer(choice=Choice.BUDGET, budget=3.0))
        assert run.request.budget == 3.0 and project.reviews == 1 and run.stage is Stage.PUBLISHING

    def test_stop_ends_the_run_where_it_is(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.STOP))
        assert run.stage is Stage.STOPPED and project.writes == 0 and runs.waiting("sleep") is None

    def test_a_run_name_is_used_once_and_only_a_waiting_run_takes_an_answer(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        begin(runs, request(), tmp_path)
        with pytest.raises(ValueError, match="exists already"):
            runs.start(request(), tmp_path)
        runs.answer("sleep", Answer(choice=Choice.STOP))
        with pytest.raises(ValueError, match="isn't waiting"):
            runs.answer("sleep", Answer(choice=Choice.YES))

    def test_a_stage_may_run_langgraph_itself(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])
        runs = pipeline(project, ledger, NestedSources(ledger))
        run = begin(runs, request(), tmp_path)
        assert run.stage is Stage.SOURCES

    def test_a_run_stopped_by_an_error_says_so_and_retries_from_that_step(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])
        runs = pipeline(project, ledger, FlakySources(ledger))
        runs.start(request(), tmp_path)
        with pytest.raises(RuntimeError):
            runs.answer("sleep", Answer(choice=Choice.YES))
        failure = runs.failed("sleep")
        assert failure is not None and "find" in failure and "503" in failure
        assert "STOPPED BY AN ERROR" in runs.report("sleep") and "--choice retry" in runs.report("sleep")
        with pytest.raises(ValueError, match="isn't waiting"):
            runs.answer("sleep", Answer(choice=Choice.YES))  # only a retry restarts it
        run = runs.answer("sleep", Answer(choice=Choice.RETRY))
        assert run.stage is Stage.SOURCES and runs.failed("sleep") is None

    def test_sources_cannot_be_approved_while_the_folder_is_empty(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        (tmp_path / "sources" / "a-paper.txt").unlink()  # nothing downloaded, nothing added
        with pytest.raises(ValueError, match="no documents"):
            runs.answer("sleep", Answer(choice=Choice.YES))
        assert project.writes == 0 and runs.waiting("sleep") is not None
        (tmp_path / "sources" / "fetched-by-hand.pdf").write_text("x")
        assert runs.answer("sleep", Answer(choice=Choice.YES)).stage is Stage.PUBLISHING

    def test_the_sources_question_shows_the_folder_as_it_is_now(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, ListingSources(ledger))
        begin(runs, request(), tmp_path)
        assert "**not here yet**" in runs.report("sleep")
        (tmp_path / "sources" / "fetched.txt").write_text("Gone\nA. Author, the text.")
        assert "`fetched.txt`" in runs.report("sleep") and "not here yet" not in runs.report("sleep")

    def test_a_waiting_run_survives_a_restart(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19])
        path = tmp_path / "runs.sqlite"
        first = DocumentPipeline.open(
            Stages(FakeSources(ledger), project, project, FakePage(), ledger), Policy.load(), path
        )
        begin(first, request(), tmp_path)
        first.close()
        again = DocumentPipeline.open(
            Stages(FakeSources(ledger), project, project, FakePage(), ledger), Policy.load(), path
        )
        assert again.waiting("sleep") is not None
        run = again.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHING

    def test_a_run_started_with_its_own_policy_keeps_it_after_a_restart(self, tmp_path: Path) -> None:
        own = tmp_path / "policy.yaml"
        own.write_text(Policy.DEFAULT.read_text() + "review_rounds: 0\n")
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19])
        path = tmp_path / "runs.sqlite"
        first = DocumentPipeline.open(
            Stages(FakeSources(ledger), project, project, FakePage(), ledger), Policy.load(own), path
        )
        begin(first, request().model_copy(update={"policy": own}), tmp_path / "run")
        first.close()
        again = DocumentPipeline.open(  # `approve` opens the pipeline with the default policy
            Stages(FakeSources(ledger), project, project, FakePage(), ledger), Policy.load(), path
        )
        run = again.answer("sleep", Answer(choice=Choice.YES))
        assert run.stage is Stage.PUBLISHING and project.writes == 1
        assert project.reviews == 0  # the run's policy: no review rounds; the default would review once

    def test_a_writing_that_leaves_no_document_stops_the_run_before_any_check(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19], empty=True)
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        with pytest.raises(RuntimeError, match="no sections"):
            runs.answer("sleep", Answer(choice=Choice.YES))
        failure = runs.failed("sleep")
        assert failure is not None and "write" in failure and project.reviews == 0

    def test_an_audit_that_finds_no_citations_stops_the_run_instead_of_reviewing(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[-1])  # 0 of 0 counted as 0% once, and a $1.35 review followed
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        with pytest.raises(RuntimeError, match="no cited statements"):
            runs.answer("sleep", Answer(choice=Choice.YES))
        assert project.reviews == 0


class TestAuditTrend:
    @staticmethod
    def audit(supported: int) -> AuditResult:
        return AuditResult(supported=supported, partly=0, unsupported=10 - supported, unruled=0)

    @staticmethod
    def run(*audits: AuditResult) -> DocumentRun:
        return DocumentRun(request=request(), folder=Path("run"), audits=audits)

    def test_a_round_that_lowers_the_support_is_named(self) -> None:
        moved = self.audit(7).model_copy(update={"moved": 0.7})
        line = DocumentPipeline.trend(self.run(self.audit(7), self.audit(9), moved))
        assert "70% → 90% → 70%" in line
        assert "below an earlier 90%" in line

    def test_a_rising_support_is_only_listed_and_one_audit_not_at_all(self) -> None:
        assert "below" not in DocumentPipeline.trend(self.run(self.audit(7), self.audit(9)))
        assert DocumentPipeline.trend(self.run(self.audit(7))) == ""

    def test_two_whole_audits_that_differ_say_nothing_of_the_round_between(self) -> None:
        assert "below" not in DocumentPipeline.trend(self.run(self.audit(9), self.audit(7)))


class TestCutShort:
    def test_a_step_a_limit_cuts_short_waits_to_be_retried_not_carried_on(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[19, 19], held=1)
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        run = runs.answer("sleep", Answer(choice=Choice.YES))
        question = runs.waiting("sleep")
        assert question is not None and question.title == "A spending limit stopped the run"
        assert "machine-wide limit" in question.details and Choice.RETRY in question.choices
        assert run.audits == () and run.blocked == "write"  # nothing audited or reviewed on a cut-short draft
        run = runs.answer("sleep", Answer(choice=Choice.RETRY))
        assert project.writes == 2 and run.stage is Stage.PUBLISHING and run.held is None


class TestRunning:
    def test_a_step_running_elsewhere_reads_as_running_and_takes_no_answer(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger)
        begin(runs, request(), tmp_path)
        assert not (tmp_path / Working.NAME).exists()  # the marker goes when the step ends
        with Working(tmp_path):
            assert runs.view("sleep").running and "running" in runs.line("sleep")
            with pytest.raises(ValueError, match="running a step now"):
                runs.answer("sleep", Answer(choice=Choice.YES))
        assert not runs.view("sleep").running

    def test_the_sources_folder_is_not_written_while_a_step_runs(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = pipeline(FakeProject(ledger, shares=[19, 19]), ledger, ListingSources(ledger))
        run = begin(runs, request(), tmp_path)
        listing = run.sources / ReadingFolder.LISTING
        assert run.stage is Stage.SOURCES and (run.sources / ReadingFolder.RECORDS).is_file()
        listing.unlink(missing_ok=True)
        with Working(tmp_path):
            runs.view("sleep")
        assert not listing.exists()  # going back to a pause deletes this folder meanwhile
        runs.view("sleep")
        assert listing.exists()  # refreshed once nothing runs

    def test_a_marker_left_by_a_dead_process_is_not_running(self, tmp_path: Path) -> None:
        (tmp_path / Working.NAME).write_text("999999999")
        assert not Working(tmp_path).active()


def flaw(evidence: str, kind: FlawKind = FlawKind.REVISE) -> Finding:
    return Finding(
        where="Batching", evidence=evidence, flaw="The average is wrong.", fix="Recompute it.", kind=kind
    )


class TestTheUsersChanges:
    """The publishing pause: the red team's findings to keep or untick, the user's own instructions, one
    round of changes, and back to the pause."""

    def ready(
        self, tmp_path: Path, project: FakeProject, ledger: Ledger, sources: FakeSources | None = None
    ) -> DocumentPipeline:
        runs = pipeline(project, ledger, sources)
        begin(runs, request(), tmp_path)
        (tmp_path / "document.md").write_text("## Batching\n\nEach expert receives Bk/E tokens on average.\n")
        runs.answer("sleep", Answer(choice=Choice.YES))
        return runs

    def test_the_red_team_looks_last_and_its_findings_wait_for_the_user(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])
        project.flaws = [
            flaw("Each expert receives Bk/E tokens"),
            flaw("[^3]: plato.stanford.edu", FlawKind.FRAMEWORK),
        ]
        runs = self.ready(tmp_path, project, ledger)
        question = runs.waiting("sleep")
        assert project.attacks == 1 and question is not None and question.instructions
        assert question.items == ('Batching: The average is wrong. ("Each expert receives Bk/E tokens")',)
        assert "other remarks" in question.details and Choice.REVISE in question.choices
        assert "--choice revise" in runs.report("sleep")

    def test_revise_makes_the_ticked_findings_and_the_instructions_then_comes_back(
        self, tmp_path: Path
    ) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17, 18])
        project.flaws = [flaw("Each expert receives Bk/E tokens"), flaw("tokens on average")]
        runs = self.ready(tmp_path, project, ledger)
        run = runs.answer(
            "sleep", Answer(choice=Choice.REVISE, drop=(2,), add=(" No  'first', 'second' in bullets ",))
        )
        assert (
            project.revisions
            == [
                Revision(
                    findings=(project_flaw := flaw("Each expert receives Bk/E tokens"),),
                    instructions=("No 'first', 'second' in bullets",),
                )
            ]
            and project_flaw.kind is FlawKind.REVISE
        )
        assert run.stage is Stage.PUBLISHING and run.revisions == 1 and run.revision is None
        assert [a.supported for a in run.audits] == [
            12,
            17,
            18,
        ] and project.attacks == 2  # audited, looked at again
        assert any("not made, no section holds it: References" in n for n in run.notes)
        question = runs.waiting("sleep")
        assert (
            question is not None and question.items == () and "your rounds of changes: 1" in question.details
        )
        assert runs.answer("sleep", Answer(choice=Choice.YES)).stage is Stage.PUBLISHED

    def test_a_change_that_needs_a_source_sets_off_its_own_search(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17, 18])
        project.flaws = [flaw("Each expert receives Bk/E tokens")]
        sources = FakeSources(ledger)
        runs = self.ready(tmp_path, project, ledger, sources)
        found = Material(section="Batching", lacks="How load varies.", files=("load.pdf",))
        vain = Material(section="Batching", lacks="Who said it first.", files=())
        sources.material = (found, vain)
        run = runs.answer("sleep", Answer(choice=Choice.REVISE))
        assert project.revisions[0].material == (found, vain)
        assert "Batching lacked: How load varies. Sources added: load.pdf" in run.notes
        assert run.sought == ("Who said it first.",)
        question = runs.waiting("sleep")
        assert question is not None and "no source found:\n- Who said it first." in question.details

    def test_the_search_a_change_needs_waits_for_the_budget(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17, 18])
        project.flaws = [flaw("Each expert receives Bk/E tokens")]
        runs = self.ready(tmp_path, project, ledger)
        ledger.usd = 2.9
        run = runs.answer("sleep", Answer(choice=Choice.REVISE))
        assert run.blocked == "gather" and project.revisions == []
        runs.answer("sleep", Answer(choice=Choice.BUDGET, budget=6.0))
        assert len(project.revisions) == 1

    def test_answers_that_cant_be_made_are_refused(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])
        project.flaws = [flaw("Each expert receives Bk/E tokens")]
        runs = self.ready(tmp_path, project, ledger)
        with pytest.raises(ValueError, match="nothing to revise"):
            runs.answer("sleep", Answer(choice=Choice.REVISE, drop=(1,)))
        with pytest.raises(ValueError, match="go with revise"):
            runs.answer("sleep", Answer(choice=Choice.YES, add=("Shorter, please",)))
        with pytest.raises(ValueError, match="isn't in the document word for word"):
            runs.answer(
                "sleep", Answer(choice=Choice.REVISE, add=('Fix "the experts are idle most of the time"',))
            )
        with pytest.raises(ValueError, match="no finding numbered 2"):
            runs.answer("sleep", Answer(choice=Choice.REVISE, drop=(2,)))
        assert project.revisions == []
        # unticked findings sent with yes (as the studio's form does) are only ignored
        assert runs.answer("sleep", Answer(choice=Choice.YES, drop=(1,))).stage is Stage.PUBLISHED

    def test_a_red_team_that_fails_leaves_the_pause_without_findings(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17])
        project.broken = True
        runs = self.ready(tmp_path, project, ledger)
        run = runs.run("sleep")
        question = runs.waiting("sleep")
        assert run.stage is Stage.PUBLISHING and question is not None and question.items == ()
        assert any(n.startswith("the red team failed") for n in run.notes)


class TestEarlierVersion:
    """The publishing pause after rounds that lowered the support: the best earlier version can be
    published instead, from the run's history (2026-12-21, the production run the stand-in had to stop)."""

    def lowered(self, tmp_path: Path, ledger: Ledger, shares: list[int]) -> DocumentPipeline:
        project = FakeProject(ledger, shares=shares)
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        (tmp_path / "document.md").write_text("## Batching\n\nThe first version.\n")
        runs.answer("sleep", Answer(choice=Choice.YES))  # written, reviewed, audited: at the publishing
        (tmp_path / "document.md").write_text("## Batching\n\nThe second version.\n")
        runs.answer("sleep", Answer(choice=Choice.REVISE, add=("Shorter, please",)))
        return runs

    def test_a_worse_latest_version_offers_the_best_earlier_one(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = self.lowered(tmp_path, ledger, shares=[12, 17, 15])
        run, question = runs.run("sleep"), runs.waiting("sleep")
        assert question is not None and Choice.EARLIER in question.choices
        assert "best audit (85%)" in question.details
        offered = [c.name for c in runs.pause(run.model_copy(update={"revisions": 2}), question).choices]
        assert offered == ["yes", "earlier", "stop"]  # the stand-in, out of rounds, isn't left only stop

    def test_earlier_publishes_the_version_that_had_the_best_audit(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = self.lowered(tmp_path, ledger, shares=[12, 17, 15])
        run = runs.answer("sleep", Answer(choice=Choice.EARLIER, by="fake:stand-in", reasons="85% beat 75%"))
        assert run.stage is Stage.PUBLISHED and run.audits[-1].supported == 17 and run.revisions == 0
        assert (tmp_path / "document.md").read_text() == "## Batching\n\nThe first version.\n"
        last = runs.history("sleep")[-2].answer
        assert last is not None and last.choice is Choice.YES and last.by == "fake:stand-in"
        assert last.reasons is not None and last.reasons.startswith("published the earlier version")

    def test_a_drop_the_sampling_could_explain_offers_no_earlier_one(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = self.lowered(tmp_path, ledger, shares=[12, 17, 15])
        run = runs.run("sleep")
        last = run.audits[-1]
        for update in ({"error": 0.06}, {"moved": 0.84}):  # two errors of 6 points; one point
            audits = (*run.audits[:-1], last.model_copy(update=update))
            assert not DocumentPipeline.worse(run.model_copy(update={"audits": audits}))

    def test_a_better_or_equal_latest_version_offers_no_earlier_one(self, tmp_path: Path) -> None:
        ledger = Ledger()
        runs = self.lowered(tmp_path, ledger, shares=[12, 17, 17])
        question = runs.waiting("sleep")
        assert question is not None and Choice.EARLIER not in question.choices
        with pytest.raises(ValueError, match="can't take earlier"):
            runs.answer("sleep", Answer(choice=Choice.EARLIER))


class TestLackingStatements:
    def test_the_audits_statements_short_of_support_are_findings_to_fix(self, tmp_path: Path) -> None:
        ledger = Ledger()
        project = FakeProject(ledger, shares=[12, 17, 18])
        lacking = Finding(where="B", evidence="A claim.", flaw="Partly.", fix="Cut.", kind=FlawKind.REVISE)
        project.lacking = (lacking,)
        runs = pipeline(project, ledger)
        begin(runs, request(), tmp_path)
        runs.answer("sleep", Answer(choice=Choice.YES))
        question = runs.waiting("sleep")
        assert question is not None and question.items == ('B: Partly. ("A claim.")',)
        runs.answer("sleep", Answer(choice=Choice.REVISE))
        assert project.revisions[0].findings == (lacking,)

    def test_they_are_placed_at_their_section_with_the_referees_reason(self, tmp_path: Path) -> None:
        (tmp_path / "sections").mkdir()
        (tmp_path / "sections" / "02-b.md").write_text("## Batching\n\nA claim [@s].\n")
        record = AuditRecord(
            statements=("A claim [@s].",),
            rulings={"A claim [@s].": Support.PARTLY},
            reasons={"A claim [@s].": "it says less"},
        )
        found = ProjectStage.lacking(record, CitationAudit.cited(tmp_path), tmp_path)
        assert [f.where for f in found] == ["Batching"] and "it says less" in found[0].flaw
