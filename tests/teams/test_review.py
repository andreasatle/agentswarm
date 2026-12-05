from pathlib import Path

import pytest
from pydantic import BaseModel

from agentswarm.board.artifacts import ArtifactFactory
from agentswarm.core.config import ClaimsConfig, ReviewConfig, WholeConfig
from agentswarm.core.domain import (
    Attacked,
    Escalated,
    EscalationResolved,
    Event,
    OutlineEntry,
    Perspective,
    Resolution,
    Scored,
    SectionAssigned,
    Sized,
    TeamName,
)
from agentswarm.evaluation.citations import CitationAnswer, CitationRequest, Support
from agentswarm.evaluation.redteam import DocumentAttack, DocumentRedTeam, Finding, Findings, FlawKind
from agentswarm.gating.checks import TutorialCheck
from agentswarm.gating.samples import TutorialRun
from agentswarm.llm.workers import FakeWorker, Step, Toolbox
from agentswarm.teams.claims import ClaimChecker, ClaimVerdict, WholeParts
from agentswarm.teams.referee import FindingAnswer, FindingRequest, FindingRulings, Referee
from agentswarm.teams.review import Evidence, ReviewCampaign, ReviewFinding, ReviewFindings, ReviewRequest
from agentswarm.workspace.sandbox import LocalSandbox
from tests.support.harness import Harness
from tests.support.tutorial import TutorialRepository

SECTION = "## Tagging\n\nThe tagger reaches 99% accuracy [@p1].\nIt was trained on one million words [@p1].\n"
SOURCE = "# Tagging with Little Data\n\n## Results\n\nThe tagger reaches 97.1% accuracy on the test set.\n"
BRIEF = "# The brief\n\nA guide for a newcomer, at most 3000 words.\n"
WRONG = Evidence(file="sections/01-tagging.md", quote="The tagger reaches 99% accuracy")
SAYS = Evidence(file="sources/p1.md", quote="reaches 97.1% accuracy on the test set")


def review(*evidence: Evidence, title: str = "wrong accuracy") -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        finding = ReviewFinding(
            title=title, problem="the paper reports 97.1%, not 99%", fix="say 97.1%", evidence=evidence
        )
        return ReviewFindings(summary="reviewed", findings=(finding,))

    return step


def ruling(confirmed: bool) -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        answer = FindingAnswer(
            number=1, reason="the source says 97.1%", shown=confirmed, matters=True, fits=True
        )
        return FindingRulings(rulings=[answer])

    return step


class Review:
    """A finished guide on the base level, and a review campaign over its one section."""

    def __init__(
        self,
        tmp_path: Path,
        reviewer: list[Step[BaseModel]],
        referee: list[Step[BaseModel]],
        perspectives: tuple[Perspective, ...] = (Perspective.FACTS,),
        checker: list[Step[BaseModel]] | None = None,  # the claim checker's script, for `claims`
        max_rounds: int | None = None,
        finding_referee: list[Step[BaseModel]] | None = None,  # its own referee for findings, when given
        red_team: list[Step[BaseModel]] | None = None,  # the red team's script, for `whole`
        tutorial: TutorialCheck | None = None,  # runs the blocks, for `runs`
        section: str = SECTION,
    ) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.h = Harness(tmp_path)
        level = self.h.repository.checkout_level(Harness.LADDER.base)
        level.write("sections/01-tagging.md", section)
        level.write("sections/.gitkeep", "")
        level.write("sources/p1.md", SOURCE)
        level.write("docs/brief.md", BRIEF)
        level.commit("a guide")
        level.remove()
        self.reviewer = FakeWorker(reviewer)
        self.referee = FakeWorker(referee)
        self.checker = FakeWorker(checker or [])
        self.finding_referee = FakeWorker(finding_referee or [])
        claims = ClaimsConfig(model="cheap") if checker is not None else None
        self.red_team = FakeWorker(red_team or [])
        whole = WholeConfig(model="gemini") if red_team is not None else None
        config = ReviewConfig(
            model="rev",
            referee="ref",
            perspectives=perspectives,
            claims=claims,
            max_rounds=max_rounds,
            whole=whole,
            runs="tutorial" if tutorial is not None else None,
        )
        self.campaign = ReviewCampaign(
            config,
            Harness.NORTH_STAR,
            self.h.board,
            self.h.repository,
            Harness.LADDER,
            ArtifactFactory(self.h.board, Harness.LADDER),
            self.reviewer,
            Referee(self.referee, "deepseek", ()),
            claims=ClaimChecker(self.checker, WholeParts()) if checker is not None else None,
            finding_referee=Referee(self.finding_referee, "fast", ())
            if finding_referee is not None
            else None,
            red_team=DocumentRedTeam(self.red_team) if red_team is not None else None,
            tutorial=tutorial,
        )

    def events(self) -> list[Event]:
        return [e.event for e in self.h.log.read()]

    def attacked(self) -> Attacked:
        return next(e for e in self.events() if isinstance(e, Attacked))


class TestFindingAnswer:
    def test_confirmed_only_when_shown_matters_and_fits(self) -> None:
        def answer(shown: bool, matters: bool, fits: bool) -> bool:
            return FindingAnswer(number=1, reason="r", shown=shown, matters=matters, fits=fits).confirmed

        assert answer(True, True, True)
        assert (
            not answer(False, True, True) and not answer(True, False, True) and not answer(True, True, False)
        )


class TestReviewCampaign:
    async def test_findings_go_to_their_own_referee_when_the_review_names_one(self, tmp_path: Path) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)], [], finding_referee=[ruling(True), ruling(True)])
        assert await r.campaign.step() == 1
        assert r.attacked().confirmed == 1
        assert not r.referee.calls and len(r.finding_referee.calls) == 2

    async def test_a_confirmed_finding_becomes_a_revision_the_writer_tries_whole(
        self, tmp_path: Path
    ) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)], [ruling(True), ruling(True)])
        assert await r.campaign.step() == 1
        attacked = r.attacked()
        assert (attacked.section, attacked.focus, attacked.confirmed) == (
            "sections/01-tagging.md",
            "facts",
            1,
        )
        task = next(a for a in r.h.board.current().artifacts() if a.id == attacked.tasks[0])
        assert task.level == Harness.LADDER.lowest
        assert "Revise sections/01-tagging.md" in task.task and "97.1%" in task.task
        assert any(isinstance(e, Sized) and e.fits and e.artifact == task.id for e in r.events())
        ruled = r.referee.calls[0][1]
        assert isinstance(ruled, FindingRequest)
        (reported,) = ruled.findings
        assert [e.file for e in reported.evidence] == ["sections/01-tagging.md", "sources/p1.md"]
        assert "97.1% accuracy" in reported.evidence[1].context
        assert "<sections/01-tagging.md>" in ruled.document  # the whole guide: is it missing everywhere?

    async def test_a_revision_carries_its_sections_assignment_so_the_writer_answers_it_typed(
        self, tmp_path: Path
    ) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)], [ruling(True), ruling(True)])
        writing = r.h.create(task="Write sections/01-tagging.md")
        entry = OutlineEntry(title="Tagging", covers="the tagger", sources=("p1",), words=300)
        r.h.board.append(
            [
                SectionAssigned(artifact=writing.id, path="sections/01-tagging.md", section=entry),
                # its writing is done (here: dropped), or the review waits for the document to be written
                EscalationResolved(artifact=writing.id, resolution=Resolution.DROP),
            ]
        )
        await r.campaign.step()
        (task,) = r.attacked().tasks
        assigned = [e for e in r.events() if isinstance(e, SectionAssigned) and e.artifact == task]
        assert [(a.path, a.section) for a in assigned] == [("sections/01-tagging.md", entry)]

    async def test_evidence_that_isnt_there_or_doesnt_fit_the_perspective_is_dropped_unruled(
        self, tmp_path: Path
    ) -> None:
        made_up = Evidence(file="sources/p1.md", quote="reaches 99% accuracy on the test set")
        invented = Review(tmp_path / "i", [review(WRONG, made_up)], [])
        await invented.campaign.step()
        coverage = Review(tmp_path / "c", [review(WRONG)], [], perspectives=(Perspective.COVERAGE,))
        await coverage.campaign.step()  # a coverage finding must quote the source with the missing content
        assert "not in the file it names" in invented.attacked().dropped[0]
        assert "1 of the sources" in coverage.attacked().dropped[0]
        assert not invented.referee.calls and not coverage.referee.calls

    async def test_a_rejected_finding_is_shown_to_the_next_review(self, tmp_path: Path) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)] * 2, [ruling(False), ruling(False)])
        await r.campaign.step()  # round 1: rejected
        await r.campaign.step()  # round 2: the same section, told what was rejected and why
        request = r.reviewer.calls[1][1]
        assert isinstance(request, ReviewRequest)
        assert request.rejected == (
            "wrong accuracy: the paper reports 97.1%, not 99% (rejected: the source says 97.1%)",
        )

    async def test_every_section_file_is_a_part_in_reading_order(self, tmp_path: Path) -> None:
        r = Review(tmp_path, [], [])
        level = r.h.repository.checkout_level(Harness.LADDER.base)
        level.write("sections/02-parsing.md", "## Parsing\n")
        level.commit("a second section")
        parts = [p.title for p in r.campaign.parts(level)]
        level.remove()
        assert parts == ["sections/01-tagging.md", "sections/02-parsing.md"]  # .gitkeep is no section


class TestWhole:
    async def test_the_red_teams_findings_go_to_the_section_they_quote_and_the_rest_are_shown(
        self, tmp_path: Path
    ) -> None:
        def attack(toolbox: Toolbox | None) -> BaseModel:
            return Findings(
                findings=[
                    Finding(
                        where="Tagging",
                        evidence="The tagger reaches **99%** accuracy",  # emphasis the file doesn't have
                        flaw="contradicts the results section",
                        fix="say 97.1%",
                        kind=FlawKind.REVISE,
                    ),
                    Finding(
                        where="References",
                        evidence="It was trained on one million words",
                        flaw="the reference list cites a site",
                        fix="name the authors",
                        kind=FlawKind.FRAMEWORK,
                    ),
                ]
            )

        r = Review(
            tmp_path,
            [],
            [ruling(True), ruling(True)],
            perspectives=(Perspective.WHOLE,),
            red_team=[attack],
            max_rounds=1,
        )
        assert await r.campaign.step() == 1
        attacked = r.attacked()
        assert (attacked.focus, attacked.confirmed) == ("whole", 1)
        assert any(d.startswith("framework: the reference list cites a site") for d in attacked.dropped)
        sent = r.red_team.calls[0][1]
        assert isinstance(sent, DocumentAttack) and "<sections/01-tagging.md>" in sent.document
        ruled = r.referee.calls[0][1]
        assert isinstance(ruled, FindingRequest)
        assert ruled.findings[0].evidence[0].quote == "The tagger reaches 99% accuracy"  # as the file has it

    def test_the_whole_perspective_needs_a_red_team_model(self) -> None:
        with pytest.raises(ValueError, match="whole"):
            ReviewConfig(model="rev", referee="ref", perspectives=(Perspective.WHOLE,))


class TestRuns:
    async def test_the_block_that_stops_the_run_is_a_task_for_its_section_without_a_referee(
        self, tmp_path: Path
    ) -> None:
        target = TutorialRepository.target(tmp_path / "target")
        section = "## Use\n\n```bash\ncat data.txt\n```\n\n```bash\ncat missing.txt\n```\n"
        tutorial = TutorialCheck("tutorial", target, TutorialRun(LocalSandbox(), 60, scratch=tmp_path))
        r = Review(
            tmp_path / "project",
            [],
            [],
            perspectives=(Perspective.RUNS,),
            max_rounds=1,
            tutorial=tutorial,
            section=section,
        )
        assert await r.campaign.step() == 1
        attacked = r.attacked()
        assert (attacked.focus, attacked.confirmed) == ("runs", 1)
        assert "block 2" in attacked.findings[0].claim and "missing.txt" in attacked.findings[0].claim
        assert attacked.findings[0].quotes == ("cat missing.txt",)
        assert not r.referee.calls and not r.reviewer.calls  # demonstrated, not argued

    def test_the_runs_perspective_needs_a_tutorial_check(self) -> None:
        with pytest.raises(ValueError, match="runs"):
            ReviewConfig(model="rev", referee="ref", perspectives=(Perspective.RUNS,))


class TestFailures:
    async def test_refused_calls_stop_the_run_with_a_notice_and_never_count_as_quiet(
        self, tmp_path: Path
    ) -> None:
        r = Review(tmp_path, [], [])  # every review call fails: no credits, say
        assert [await r.campaign.step() for _ in range(5)] == [1, 1, 1, 0, 0]
        views = r.h.board.current()
        assert all(a.failed for a in views.attacks()) and not r.campaign.mine(views)
        assert not r.campaign.done(r.campaign.mine(views), 1)  # no quiet round was had
        notices = [e for e in views.project_escalations() if "failed 3 times in a row" in e.reason]
        assert len(notices) == 1
        r.h.board.append(
            [Scored(level=Harness.LADDER.base, commit="c", seen=None, held_out=None, spent_usd=0.0)]
        )
        assert await r.campaign.step() == 1  # a new run (it starts with a score) tries again


class TestWaiting:
    async def test_no_review_while_a_section_is_unwritten_even_one_waiting_for_a_person(
        self, tmp_path: Path
    ) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)], [ruling(True), ruling(True)])
        task = ArtifactFactory(r.h.board, Harness.LADDER).create("Write sections/02.md", TeamName("briefer"))
        r.h.board.append([Escalated(artifact=task.id, reason="every model failed")])
        assert await r.campaign.step() == 0 and not r.reviewer.calls


class TestMaterial:
    async def test_the_reviewer_gets_the_cited_sources_in_one_call(self, tmp_path: Path) -> None:
        r = Review(tmp_path, [review(WRONG, SAYS)], [ruling(True), ruling(True)])
        await r.campaign.step()
        request = r.reviewer.calls[0][1]
        assert isinstance(request, ReviewRequest)
        assert [m.name for m in request.material] == ["p1"] and "97.1% accuracy" in request.material[0].text
        assert request.document == ""  # the whole document only for the consistency perspective


def claim(support: Support, quote: str = "") -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        return ClaimVerdict(reason="the paper reports 97.1%", support=support, source_quote=quote)

    return step


def audited(support: Support) -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        return CitationAnswer(reason="the paper reports 97.1%", support=support)

    return step


class TestClaims:
    async def test_each_cited_statement_is_checked_and_the_unsupported_go_to_the_referee(
        self, tmp_path: Path
    ) -> None:
        r = Review(
            tmp_path,
            [],
            [audited(Support.UNSUPPORTED)],
            perspectives=(Perspective.CLAIMS,),
            checker=[
                claim(Support.UNSUPPORTED, "reaches 97.1% accuracy on the test set"),
                claim(Support.SUPPORTED),
            ],
        )
        assert await r.campaign.step() == 1
        attacked = r.attacked()
        assert (attacked.focus, attacked.reported, attacked.confirmed) == ("claims", 1, 1)
        assert not r.reviewer.calls  # the expensive reviewer is never asked
        assert len(r.checker.calls) == 2  # one call per cited statement
        assert len(r.referee.calls) == 1  # one ruling a finding
        ruled = r.referee.calls[0][1]  # the referee reads the line against the source, as the audit does
        assert isinstance(ruled, CitationRequest)
        assert ruled.statement == "The tagger reaches 99% accuracy [@p1]."
        assert [(c.name, c.text) for c in ruled.sources] == [("p1", SOURCE)]
        task = next(a for a in r.h.board.current().artifacts() if a.id == attacked.tasks[0])
        assert "does not support this statement" in task.task

    async def test_a_statement_the_referee_rejected_is_not_raised_again_and_none_is_paid_for_twice(
        self, tmp_path: Path
    ) -> None:
        r = Review(
            tmp_path,
            [],
            [audited(Support.SUPPORTED)],
            perspectives=(Perspective.CLAIMS,),
            checker=[
                claim(Support.UNSUPPORTED, "reaches 97.1% accuracy on the test set"),
                claim(Support.SUPPORTED),
            ],
        )
        assert await r.campaign.step() == 1  # round 1: the referee rejects the finding
        rejected = r.attacked().rejected[0]
        assert rejected.statement == "The tagger reaches 99% accuracy [@p1]."
        assert await r.campaign.step() == 1  # round 2: the rejected line is left out, the other is cached
        second = [e for e in r.events() if isinstance(e, Attacked)][-1]
        assert (second.round, second.reported) == (2, 0)
        assert len(r.checker.calls) == 2

    async def test_a_sections_confirmed_claims_become_one_revision(self, tmp_path: Path) -> None:
        r = Review(
            tmp_path,
            [],
            [audited(Support.UNSUPPORTED), audited(Support.PARTLY)],
            perspectives=(Perspective.CLAIMS,),
            checker=[claim(Support.UNSUPPORTED), claim(Support.PARTLY)],
        )
        assert await r.campaign.step() == 1
        attacked = r.attacked()
        assert (attacked.reported, attacked.confirmed, len(attacked.tasks)) == (2, 2, 1)
        assert {f.task for f in attacked.findings} == set(attacked.tasks)
        task = next(a for a in r.h.board.current().artifacts() if a.id == attacked.tasks[0])
        assert "2 cited statements" in task.task
        assert "99% accuracy" in task.task and "one million words" in task.task

    def test_a_review_stops_after_its_rounds_quiet_or_not(self, tmp_path: Path) -> None:
        r = Review(tmp_path, [], [], perspectives=(Perspective.CLAIMS,), checker=[], max_rounds=2)
        busy = Attacked(
            round=1, section="s.md", focus=Perspective.CLAIMS, commit="c", model="m", reported=1, confirmed=1
        )
        assert not r.campaign.done([busy], pairs=1)
        assert r.campaign.done([busy, busy.model_copy(update={"round": 2})], pairs=1)

    def test_the_claims_perspective_needs_a_checker_model(self) -> None:
        with pytest.raises(ValueError, match="needs `claims:`"):
            ReviewConfig(model="rev", referee="ref", perspectives=(Perspective.CLAIMS,))


class TestBatchedRulings:
    async def test_a_reviews_findings_are_ruled_together_and_only_the_undecided_are_asked_again(
        self, tmp_path: Path
    ) -> None:
        def two(toolbox: Toolbox | None) -> BaseModel:
            def finding(title: str) -> ReviewFinding:
                return ReviewFinding(title=title, problem="p", fix="f", evidence=(WRONG, SAYS))

            return ReviewFindings(summary="reviewed", findings=(finding("first"), finding("second")))

        def vote(first: bool, second: bool | None) -> Step[BaseModel]:
            def step(toolbox: Toolbox | None) -> BaseModel:
                rulings = [FindingAnswer(number=1, reason="r1", shown=first, matters=True, fits=True)]
                if second is not None:
                    rulings.append(
                        FindingAnswer(number=2, reason="r2", shown=second, matters=True, fits=True)
                    )
                return FindingRulings(rulings=rulings)

            return step

        # votes: 1 is confirmed twice; 2 is split, so only 2 is asked a third time, and rejected
        r = Review(tmp_path, [two], [vote(True, True), vote(True, False), vote(False, False)])
        await r.campaign.step()
        asked = [call[1] for call in r.referee.calls]
        assert all(isinstance(a, FindingRequest) for a in asked)
        assert [[f.number for f in a.findings] for a in asked if isinstance(a, FindingRequest)] == [
            [1, 2],
            [1, 2],
            [2],
        ]
        attacked = r.attacked()
        assert attacked.confirmed == 1 and attacked.dropped == ("second: not confirmed: r2",)

    async def test_a_sections_confirmed_findings_become_one_revision(self, tmp_path: Path) -> None:
        def two(toolbox: Toolbox | None) -> BaseModel:
            def finding(title: str) -> ReviewFinding:
                return ReviewFinding(title=title, problem=f"{title} problem", fix="f", evidence=(WRONG, SAYS))

            return ReviewFindings(summary="reviewed", findings=(finding("first"), finding("second")))

        def both(toolbox: Toolbox | None) -> BaseModel:
            return FindingRulings(
                rulings=[
                    FindingAnswer(number=n, reason="r", shown=True, matters=True, fits=True) for n in (1, 2)
                ]
            )

        # the typed writer rewrites a section whole: two revisions of it at once would conflict
        r = Review(tmp_path, [two], [both, both])
        await r.campaign.step()
        attacked = r.attacked()
        (task,) = attacked.tasks
        assert attacked.confirmed == 2 and {f.task for f in attacked.findings} == {task}
        text = next(a.task for a in r.h.board.current().artifacts() if a.id == task)
        assert "(1) first" in text and "(2) second" in text
