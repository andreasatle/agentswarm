import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentswarm.control.stand_in import StandInReply
from agentswarm.evaluation.papers import Candidate, Found, ReadingFolder
from agentswarm.evaluation.redteam import Finding, FlawKind
from agentswarm.monitor.boards import Watched
from agentswarm.pipeline.graph import DocumentPipeline
from agentswarm.pipeline.policy import Policy
from agentswarm.pipeline.run import Choice, DocumentRun, Question, RunRequest, RunView, Stage
from agentswarm.pipeline.stages import Stages
from agentswarm.studio.app import Studio
from agentswarm.studio.worker import ThreadWorker
from tests.monitor.test_monitor import CONFIG, Demo
from tests.pipeline.test_graph import FakePage, FakeProject, FakeSources, FakeStandIn, FlakySources, Ledger
from tests.support.tutorial import TutorialRepository


class InlineWorker:
    """Runs each step at once, so a test sees its result on the next page."""

    def __init__(self) -> None:
        self._errors: dict[str, str] = {}

    def submit(self, name: str, label: str, work: Callable[[], object]) -> None:
        self._errors.pop(name, None)
        try:
            work()
        except Exception as error:
            self._errors[name] = f"{type(error).__name__}: {error}"

    def busy(self, name: str) -> str | None:
        return None

    def error(self, name: str) -> str | None:
        return self._errors.get(name)


class HostileSources(FakeSources):
    """A found paper whose title carries HTML, as a search result may."""

    def find(self, run: DocumentRun, policy: Policy) -> str:
        super().find(run, policy)
        paper = Candidate(
            id="W1", title="<script>alert(1)</script>", authors=("A. Author",), year=2024, abstract=""
        )
        folder = ReadingFolder(topic="t", papers=(Found(paper=paper, why="", file=None),))
        folder.save(run.sources)
        return folder.render()


class Fixture:
    def __init__(
        self,
        tmp_path: Path,
        sources: FakeSources | None = None,
        stand_in: FakeStandIn | None = None,
        **projects: Watched,
    ) -> None:
        self.ledger = Ledger()
        self.project = FakeProject(self.ledger, shares=[19, 19, 19])  # the third: after the changes
        self.page = FakePage()
        stages = Stages(
            sources or FakeSources(self.ledger), self.project, self.project, self.page, self.ledger, stand_in
        )
        self.pipeline = DocumentPipeline(
            stages, Policy.load(), sqlite3.connect(":memory:", check_same_thread=False)
        )
        self.runs = tmp_path / "runs"
        studio = Studio(self.pipeline, Policy.load(), self.runs, InlineWorker(), projects)
        self.client = TestClient(studio.app)

    def start(self, questions: bool = True, **fields: str) -> Any:
        """Starts a run from the form and, unless told not to, approves its questions as planned."""
        form = {"topic": "sleep and memory", "reader": "a curious adult", "budget": "4"} | fields
        reply = self.client.post("/new", data=form, follow_redirects=False)
        name = "sleep-and-memory"
        if questions and reply.status_code == 303 and self.pipeline.exists(name):
            waiting = self.pipeline.waiting(name)
            if waiting is not None and waiting.items:
                self.answer("yes")
        return reply

    def answer(self, choice: str, **fields: str) -> str:
        reply = self.client.post("/runs/sleep-and-memory/answer", data={"choice": choice} | fields)
        return reply.text


class TestStudio:
    def test_a_run_with_the_stand_in_finishes_alone_and_shows_why(self, tmp_path: Path) -> None:
        yes = StandInReply(
            checks=("read the document",), choice="yes", text=(), reasons="Nothing left to fix."
        )
        stand_in = FakeStandIn(
            {"Approve the questions": yes, "Approve the sources": yes, "Approve publishing": yes}
        )
        f = Fixture(tmp_path, stand_in=stand_in)
        assert 'name="stand_in" value="on" checked' in f.client.get("/new").text  # on by default
        f.start(questions=False, stand_in="on")
        assert f.pipeline.run("sleep-and-memory").stage is Stage.PUBLISHED
        page = f.client.get("/runs/sleep-and-memory").text
        assert "the stand-in published" in page and "Nothing left to fix." in page

    def test_a_pause_the_stand_in_left_can_be_handed_back_to_it(self, tmp_path: Path) -> None:
        yes = StandInReply(
            checks=("read the document",), choice="yes", text=(), reasons="Nothing left to fix."
        )
        wrong = StandInReply(checks=("read it",), choice="maybe", text=(), reasons="Unsure.")
        stand_in = FakeStandIn(
            {
                "Approve the questions": yes,
                "Approve the sources": yes,
                "Approve publishing": [wrong, wrong, yes],
            }
        )
        f = Fixture(tmp_path, stand_in=stand_in)
        f.start(questions=False, stand_in="on")
        page = f.client.get("/runs/sleep-and-memory").text
        assert "Approve publishing" in page and "Let the stand-in answer" in page
        f.client.post("/runs/sleep-and-memory/stand-in")
        assert f.pipeline.run("sleep-and-memory").stage is Stage.PUBLISHED

    def test_a_pause_the_user_goes_back_to_is_theirs_in_a_run_with_the_stand_in(self, tmp_path: Path) -> None:
        yes = StandInReply(
            checks=("read the document",), choice="yes", text=(), reasons="Nothing left to fix."
        )
        stand_in = FakeStandIn(
            {"Approve the questions": yes, "Approve the sources": yes, "Approve publishing": yes}
        )
        f = Fixture(tmp_path, stand_in=stand_in)
        f.start(questions=False, stand_in="on", budget="9")
        publishing = f.pipeline.history("sleep-and-memory")[2]
        page = f.client.post(f"/runs/sleep-and-memory/moments/{publishing.id}/continue").text
        assert "Approve publishing" in page and "Let the stand-in answer" in page
        f.answer("revise", change="Say which study this is.")
        assert f.project.revisions[0].instructions == ("Say which study this is.",)
        assert f.pipeline.run("sleep-and-memory").stage is Stage.PUBLISHED  # the stand-in after that

    def test_the_sources_pause_searches_for_more_and_asks_again(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        page = f.client.get("/runs/sleep-and-memory").text
        assert 'class="search-more"' in page and 'value="search"' in page
        page = f.answer("search", own="nap studies\n\nSleep and Memory\n")
        assert "Approve the sources" in page and "Found for you: nap studies; Sleep and Memory" in page
        assert f.pipeline.run("sleep-and-memory").searches == 1

    def test_a_run_from_the_form_to_the_page(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        assert "Expected cost" in f.client.get("/new").text
        reply = f.start()
        assert reply.status_code == 303 and reply.headers["location"] == "/runs/sleep-and-memory"
        page = f.client.get("/runs/sleep-and-memory").text
        assert "Waiting for you" in page and "Approve the sources" in page and "Add papers" in page
        assert "sleep and memory" in f.client.get("/").text
        page = f.answer("yes")
        assert "Approve publishing" in page and "95%" in page and f.project.writes == 1
        (f.runs / "sleep-and-memory" / "document.md").write_text("# Sleep\n\nIt helps.\n")
        assert "It helps." in f.client.get("/runs/sleep-and-memory/document").text
        page = f.answer("yes")
        assert "The page is written" in page and "homepage" not in page
        assert "page written" in f.client.get("/").text  # a finished run in the list shows its stage

    def test_a_page_left_open_at_a_pause_learns_when_the_run_moves_on(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        page = f.client.get("/runs/sleep-and-memory").text
        moment = f.client.get("/runs/sleep-and-memory/moment").text
        assert moment == "waiting: Approve the sources" and f'data-moment="{moment}"' in page
        f.answer("yes")  # as from another tab
        assert f.client.get("/runs/sleep-and-memory/moment").text == "waiting: Approve publishing"

    def test_a_tutorial_from_a_repository_starts_at_its_sources(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        repository = TutorialRepository.target(tmp_path / "repo").repository
        reply = f.start(questions=False, repository=str(repository))
        assert reply.status_code == 303
        page = f.client.get("/runs/sleep-and-memory").text
        assert "Approve the sources" in page and "Approve the questions" not in page
        run = f.pipeline.run("sleep-and-memory")
        assert run.request.repository == repository.resolve() and run.request.commit == "HEAD"
        assert run.questions == () and f.ledger.usd == pytest.approx(0.05)  # found, nothing planned

    def test_a_repository_that_isnt_one_is_refused_on_the_form(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        page = f.start(repository=str(tmp_path / "nowhere")).text
        assert "is not a git repository with a commit HEAD" in page and not f.pipeline.exists(
            "sleep-and-memory"
        )
        repository = TutorialRepository.target(tmp_path / "repo").repository
        page = f.start(repository=str(repository), commit="no-such-branch").text
        assert "a commit no-such-branch" in page
        page = f.start(repository=str(repository), urls="https://example.org").text
        assert "the repository as its only sources" in page and not f.pipeline.exists("sleep-and-memory")

    def test_the_questions_are_ticked_and_the_unticked_ones_left_out(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start(questions=False)
        page = f.client.get("/runs/sleep-and-memory").text
        assert "Approve the questions" in page and page.count('type="checkbox" name="keep"') == 3
        assert "What does a nap do?" in page and "Add papers" not in page
        assert 'name="own"' in page
        reply = f.client.post(
            "/runs/sleep-and-memory/answer",
            data={"choice": "yes", "ticks": "3", "keep": ["1", "3"], "own": "Why do we dream?\n\n"},
        )
        assert "Approve the sources" in reply.text
        run = f.pipeline.run("sleep-and-memory")
        assert run.questions == (
            "How does sleep consolidate memory?",
            "Who studied it first?",
            "Why do we dream?",
        )

    def test_at_the_publishing_the_user_keeps_findings_and_writes_changes(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.project.flaws = [
            Finding(
                where="Naps", evidence="A nap helps", flaw="Overstated.", fix="Hedge.", kind=FlawKind.REVISE
            ),
            Finding(
                where="Naps", evidence="Sleep helps", flaw="Vague.", fix="Say how.", kind=FlawKind.REVISE
            ),
        ]
        f.start()
        (f.runs / "sleep-and-memory" / "document.md").write_text("# Sleep\n\nA nap helps. Sleep helps.\n")
        page = f.answer("yes")
        assert "Approve publishing" in page and page.count('type="checkbox" name="keep"') == 2
        assert "Make these changes" in page and "Read the document" in page
        assert (
            "Publish as it is" in page and ">Approve<" not in page
        )  # "Approve" read as agreeing with findings
        assert 'data-confirm="Publish the document with this title' in page
        assert (
            'name="title" required value="Sleep"' in page
        )  # the writers' title, to change before publishing
        assert 'name="change"' in page and "Add a change" in page
        reply = f.client.post(
            "/runs/sleep-and-memory/answer",
            data={
                "choice": "revise",
                "ticks": "2",
                "keep": "2",
                "change": ["No 'first', 'second' in bullets", "  ", "Hedge it"],
                "where": ["", "", ""],
                "passage": ["", "", "A nap helps"],
            },
        )
        page = reply.text
        (revision,) = f.project.revisions
        assert [x.flaw for x in revision.findings] == ["Vague."]
        assert revision.instructions == ("No 'first', 'second' in bullets", 'At "A nap helps": Hedge it')
        assert "Approve publishing" in page and "your rounds of changes: 1" in page

    def test_the_history_reads_and_continues_from_an_earlier_pause(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start(budget="9")
        folder = f.runs / "sleep-and-memory"
        (folder / "document.md").write_text("# Sleep\n\nThe first version.\n")
        f.answer("yes")
        page = f.answer("yes")
        assert "History" in page and "Published" in page and "you approved" in page
        sources = f.pipeline.history("sleep-and-memory")[1]
        publishing = f.pipeline.history("sleep-and-memory")[2]
        assert sources.title == "Approve the sources" and f"/moments/{sources.id}/continue" in page
        reply = f.client.get(f"/runs/sleep-and-memory/moments/{publishing.id}/document")
        assert "The first version." in reply.text
        page = f.client.post(f"/runs/sleep-and-memory/moments/{sources.id}/continue").text
        assert "a new version starts here" in page and "Approve the sources" in page
        assert "Add papers" in page and "version 2" in page and "Other versions" in page
        assert not (folder / "document.md").exists()  # the files as the sources pause left them
        now = f.pipeline.history("sleep-and-memory")[-1]
        assert now.current
        assert "at that moment now" in f.client.post(f"/runs/sleep-and-memory/moments/{now.id}/continue").text

    def test_unticking_every_question_is_refused(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start(questions=False)
        page = f.answer("yes", ticks="3")
        assert "nothing to write" in page and f.pipeline.run("sleep-and-memory").stage is Stage.SCOPE

    def test_the_form_says_what_is_wrong_and_keeps_what_was_typed(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        reply = f.start(budget="0")
        assert reply.status_code == 400 and "budget" in reply.text and "a curious adult" in reply.text
        f.start()
        reply = f.start()
        assert reply.status_code == 400 and "exists already" in reply.text

    def test_the_plan_warns_when_the_budget_wont_cover_every_step(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        assert "may not cover" in f.client.get("/plan", params={"words": "5000", "budget": "0.5"}).text
        assert "Within the budget" in f.client.get("/plan", params={"words": "5000", "budget": "9"}).text

    def test_papers_fetched_by_hand_keep_their_names(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        files = [("files", ("bhn155.pdf", b"%PDF-1.4", "application/pdf"))]
        page = f.client.post("/runs/sleep-and-memory/files", files=files).text
        assert "added bhn155.pdf" in page
        assert (f.runs / "sleep-and-memory" / "sources" / "bhn155.pdf").read_bytes() == b"%PDF-1.4"

    def test_a_source_is_removed_and_put_back_in_the_studio_and_the_list_says_so(
        self, tmp_path: Path
    ) -> None:
        f = Fixture(tmp_path, HostileSources(Ledger()))
        f.start()
        sources = f.runs / "sleep-and-memory" / "sources"
        (sources / "b-paper.txt").write_text("Another paper.")
        page = f.client.get("/runs/sleep-and-memory").text
        assert "The files the writers will read (2)" in page and "a-paper.txt" in page
        assert "Add or remove sources below" in page and "swap files in" not in page
        page = f.client.post("/runs/sleep-and-memory/sources/remove", data={"file": "a-paper.txt"}).text
        assert "removed a-paper.txt" in page and "Removed by you (1)" in page and "Put back" in page
        assert not (sources / "a-paper.txt").exists()
        assert "can be removed" not in page
        reply = f.client.post(
            "/runs/sleep-and-memory/sources/remove", data={"file": "../project.yaml"}, follow_redirects=False
        )
        f.client.get("/")  # the runs list doesn't take the run page's notice
        assert "no file" in f.client.get(reply.headers["location"]).text
        page = f.client.post("/runs/sleep-and-memory/sources/restore", data={"file": "a-paper.txt"}).text
        assert "put back a-paper.txt" in page and (sources / "a-paper.txt").is_file()
        f.answer("yes")
        page = f.client.post("/runs/sleep-and-memory/sources/remove", data={"file": "a-paper.txt"}).text
        assert "only while the run waits for its sources" in page

    def test_an_answer_the_run_cant_take_is_explained_and_nothing_runs(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        (f.runs / "sleep-and-memory" / "sources" / "a-paper.txt").unlink()
        page = f.answer("yes")
        assert "no documents in" in page and f.project.writes == 0
        assert "can&#39;t take budget" in f.answer("budget", budget="3")

    def test_an_error_is_shown_with_a_retry(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path, FlakySources(Ledger()))
        f.start()
        page = f.client.get("/runs/sleep-and-memory").text
        assert "Stopped by an error" in page and "503" in page and 'value="retry">Continue<' in page
        assert "only the step that was cut off (find) is done again" in page
        assert "Approve the sources" in f.answer("retry")

    def test_html_in_a_found_title_is_shown_as_text(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path, HostileSources(Ledger()))
        f.start()
        page = f.client.get("/runs/sleep-and-memory").text
        assert "<script>alert" not in page and "&lt;script&gt;alert" in page

    def test_the_board_view_serves_its_page_and_data_and_only_reads(self, tmp_path: Path) -> None:
        w = Demo(tmp_path)
        before = w.h.log.head()
        later = CONFIG.model_copy(update={"project": "later"})
        f = Fixture(
            tmp_path,
            demo=Watched(config=CONFIG, board=tmp_path / "events.sqlite"),
            later=Watched(config=later, board=tmp_path / "not-started" / "blackboard.sqlite"),
        )
        assert "AgentSwarm board" in f.client.get("/board").text
        rows: list[dict[str, Any]] = f.client.get("/api/projects").json()
        assert [(r["project"], r["started"], r["seen"]) for r in rows] == [
            ("demo", True, 0.4),
            ("later", False, None),
        ]
        assert f.client.get("/api/projects/demo/state").json()["overview"]["project"] == "demo"
        assert f.client.get(f"/api/projects/demo/artifact/{w.merged.id}").json()["id"] == w.merged.id
        assert f.client.get("/api/projects/later/state").status_code == 404
        assert w.h.log.head() == before

    def test_a_document_runs_board_is_shown_once_it_has_one(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        assert f.client.get("/api/projects").json() == []  # no configuration yet
        run = f.pipeline.run("sleep-and-memory")
        run.project.mkdir(parents=True)
        (run.project / "project.yaml").write_text(
            CONFIG.model_copy(update={"project": "doc-x"}).model_dump_json()
        )
        assert [r["project"] for r in f.client.get("/api/projects").json()] == ["doc-x"]
        assert run.stage is Stage.SOURCES


class TestRunStatus:
    def test_a_pause_the_stand_in_left_waits_and_is_no_error(self, tmp_path: Path) -> None:
        request = RunRequest(name="r", topic="t", reader="a reader", budget=1.0)
        run = DocumentRun(request=request, folder=tmp_path)
        question = Question(title="Approve publishing", details="d", choices=(Choice.YES,))
        waiting = RunView(run=run, spent=0.0, question=question)
        assert Studio.status(waiting, None, "StandInLeft: cut off") == "waiting"
        assert Studio.status(waiting.model_copy(update={"question": None}), None, "boom") == "error"

    def test_a_busy_run_says_the_step_it_is_at_not_the_answer_that_set_it_off(self, tmp_path: Path) -> None:
        f = Fixture(tmp_path)
        f.start()
        name = f.pipeline.runs()[0]
        waiting = f.pipeline.view(name)
        label = "searching for more sources"
        assert waiting.step is None and Studio.doing(waiting, label) == label  # the answer just given
        assert Studio.doing(waiting, None) is None  # not busy
        seen: list[str | None] = []
        write = f.project.write

        def watched(run: DocumentRun, policy: Policy, budget_left: float) -> Any:
            # the step is saved beside its start, so a page asked at once may show the one before
            until = time.monotonic() + 5
            while f.pipeline.view(name).step != "write" and time.monotonic() < until:
                time.sleep(0.01)
            seen.append(Studio.doing(f.pipeline.view(name), label))
            return write(run, policy, budget_left)

        f.project.write = watched  # type: ignore[method-assign]
        f.client.post(f"/runs/{name}/answer", data={"choice": "yes"})
        assert seen == ["writing"]
        assert set(Studio.STEPS) <= set(DocumentPipeline.NODES)
        alone = waiting.run.request.model_copy(update={"stand_in": True})
        handed = waiting.model_copy(update={"run": waiting.run.model_copy(update={"request": alone})})
        assert Studio.doing(handed, label) == Studio.STAND_IN
        assert Studio.doing(handed, Studio.GOING_BACK) == Studio.GOING_BACK


class TestThreadWorker:
    def test_one_step_at_a_time_per_run_and_errors_kept(self) -> None:
        worker = ThreadWorker()
        release, finished = threading.Event(), threading.Event()

        def slow() -> None:
            release.wait(5)

        def failing() -> None:
            try:
                raise RuntimeError("the provider answered 503")
            finally:
                finished.set()

        worker.submit("a", "writing", slow)
        assert worker.busy("a") == "writing"
        try:
            worker.submit("a", "again", slow)
            raise AssertionError("a busy run took a second step")
        except ValueError as error:
            assert "busy writing" in str(error)
        release.set()
        worker.submit("b", "finding sources", failing)
        finished.wait(5)
        for _ in range(100):
            if worker.busy("a") is None and worker.busy("b") is None:
                break
            threading.Event().wait(0.01)
        assert worker.busy("a") is None and worker.error("b") == "RuntimeError: the provider answered 503"
