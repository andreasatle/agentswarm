"""The studio's web app (docs/design/studio.md): document runs started, followed and answered in a browser,
and the board view beside them. It calls the same DocumentPipeline as the commands; steps that take minutes
run on a Worker, so every page answers at once."""

import html
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, ClassVar

import markdown
import uvicorn
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import ValidationError

from agentswarm.core.config import ProjectConfig
from agentswarm.evaluation.documents import DocumentImport
from agentswarm.evaluation.papers import PaperSource
from agentswarm.monitor.boards import Boards, Watched
from agentswarm.monitor.state import Summary
from agentswarm.pipeline.graph import DocumentPipeline
from agentswarm.pipeline.history import RunFiles
from agentswarm.pipeline.page import PageRenderer
from agentswarm.pipeline.policy import Policy
from agentswarm.pipeline.run import Answer, Choice, RunRequest, RunView, Stage
from agentswarm.pipeline.stages import Names, PageStage
from agentswarm.studio.worker import Worker
from agentswarm.teams.revisions import Change, UserRevisions
from agentswarm.workspace.git import Commit, GitError


class ConfigFiles:
    """Project configurations read once and again only when their file changes (by its modification time)."""

    def __init__(self) -> None:
        self._read: dict[Path, tuple[float, ProjectConfig]] = {}

    def load(self, path: Path) -> ProjectConfig | None:
        """The configuration, or None when there is no such file (yet)."""
        try:
            changed = path.stat().st_mtime
        except FileNotFoundError:
            return None
        kept = self._read.get(path)
        if kept is None or kept[0] != changed:
            kept = (changed, ProjectConfig.load(path, hosted=True))
            self._read[path] = kept
        return kept[1]


class Studio:
    HOST: ClassVar[str] = "127.0.0.1"  # this Mac only: there is no login (the user, 2026-11-01)
    PORT: ClassVar[int] = 8770
    HERE: ClassVar[Path] = Path(__file__).parent
    UPLOADS: ClassVar[str] = "uploads"  # the user's own files for a new run, beside it
    BUDGET: ClassVar[str] = "1.50"  # the form's first suggestion

    CHOICES: ClassVar[dict[Choice, str]] = {
        Choice.YES: "Approve",
        Choice.BUDGET: "Raise the budget",
        Choice.RETRY: "Try again",
        Choice.ACCEPT: "Accept as they are",
        Choice.DROP: "Leave them out",
        Choice.REVISE: "Make these changes",
        Choice.SEARCH: "Search for more",
        Choice.EARLIER: "Publish the best earlier version",
        Choice.STOP: "Stop the run",
    }
    STAGES: ClassVar[dict[Stage, str]] = {
        Stage.STARTED: "starting",
        Stage.SCOPE: "questions",
        Stage.SOURCES: "sources",
        Stage.WRITING: "writing",
        Stage.CHECKING: "checking",
        Stage.PUBLISHING: "ready to publish",
        Stage.PUBLISHED: "page written",
        Stage.STOPPED: "stopped",
    }

    def __init__(
        self,
        pipeline: DocumentPipeline,
        policy: Policy,
        runs: Path,
        worker: Worker,
        projects: Mapping[str, Watched] | None = None,  # boards to show beside the document runs'
        renderer: PageRenderer | None = None,
        port: int = PORT,
    ) -> None:
        self.port = port
        self._pipeline = pipeline
        self._policy = policy
        self._runs = runs
        self._worker = worker
        self._projects = dict(projects or {})
        self._renderer = renderer or PageRenderer()
        self._notices: dict[str, str] = {}  # a run's message for the next time its page is shown
        self._folders: dict[str, Path] = {}  # a run's folder, which never changes
        self._configs = ConfigFiles()
        self.boards = Boards(self.watched)
        self._templates = Jinja2Templates(directory=self.HERE / "templates")
        self._templates.env.filters["prose"] = self.prose
        self._templates.env.filters["usd"] = self.usd
        self.app = self.build()

    @property
    def url(self) -> str:
        return f"http://{self.HOST}:{self.port}/"

    def serve(self) -> None:
        """Until interrupted (Ctrl-C)."""
        uvicorn.run(self.app, host=self.HOST, port=self.port, log_level="warning")

    def build(self) -> FastAPI:
        app = FastAPI(title="AgentSwarm studio", docs_url=None, redoc_url=None, openapi_url=None)
        app.mount("/static", StaticFiles(directory=self.HERE / "static"), name="static")
        page: dict[str, Any] = {"response_class": HTMLResponse, "response_model": None}
        app.add_api_route("/", self.index, methods=["GET"], **page)
        app.add_api_route("/runs", self.runs_list, methods=["GET"], **page)
        app.add_api_route("/new", self.new, methods=["GET"], **page)
        app.add_api_route("/new", self.create, methods=["POST"], **page)
        app.add_api_route("/plan", self.plan, methods=["GET"], **page)
        app.add_api_route("/runs/{name}", self.run, methods=["GET"], **page)
        app.add_api_route("/runs/{name}/panel", self.panel, methods=["GET"], **page)
        app.add_api_route("/runs/{name}/moment", self.moment, methods=["GET"], **page)
        app.add_api_route("/runs/{name}/answer", self.answer, methods=["POST"], **page)
        app.add_api_route("/runs/{name}/files", self.files, methods=["POST"], **page)
        app.add_api_route("/runs/{name}/sources/remove", self.remove, methods=["POST"], **page)
        app.add_api_route("/runs/{name}/sources/restore", self.restore, methods=["POST"], **page)
        app.add_api_route("/runs/{name}/document", self.document, methods=["GET"], **page)
        app.add_api_route("/runs/{name}/moments/{moment}/document", self.earlier, methods=["GET"], **page)
        app.add_api_route("/runs/{name}/moments/{moment}/continue", self.resume, methods=["POST"], **page)
        app.add_api_route("/runs/{name}/stand-in", self.hand_over, methods=["POST"], **page)
        app.add_api_route("/board", self.board, methods=["GET"], **page)
        app.add_api_route("/api/projects", self.projects, methods=["GET"], response_model=None)
        app.add_api_route("/api/projects/{project}/state", self.state, methods=["GET"], response_model=None)
        app.add_api_route(
            "/api/projects/{project}/artifact/{artifact}", self.detail, methods=["GET"], response_model=None
        )
        return app

    # Pages

    def index(self, request: Request) -> Response:
        return self.render(request, "index.html", rows=self.rows())

    def runs_list(self, request: Request) -> Response:
        return self.render(request, "_runs.html", rows=self.rows())

    def new(self, request: Request) -> Response:
        return self.form(request, {}, None)

    def create(
        self,
        request: Request,
        topic: Annotated[str, Form()],
        reader: Annotated[str, Form()],
        budget: Annotated[str, Form()],
        source: Annotated[str, Form()] = PaperSource.WIDE.value,
        words: Annotated[str, Form()] = "",
        name: Annotated[str, Form()] = "",
        urls: Annotated[str, Form()] = "",
        goal: Annotated[str, Form()] = "",
        repository: Annotated[str, Form()] = "",
        commit: Annotated[str, Form()] = "",
        stand_in: Annotated[str, Form()] = "",
        files: Annotated[list[UploadFile] | None, File()] = None,
    ) -> Response:
        values = {
            "topic": topic,
            "reader": reader,
            "budget": budget,
            "source": source,
            "words": words,
            "name": name,
            "urls": urls,
            "goal": goal,
            "repository": repository,
            "commit": commit,
            "stand_in": stand_in,
        }
        uploads = [f for f in files or [] if f.filename]
        repo = Path(repository.strip()).expanduser() if repository.strip() else None
        ref = commit.strip() or "HEAD"
        if repo is not None:
            if uploads or urls.strip():
                return self.form(
                    request,
                    values,
                    "a tutorial from a repository has the repository as its "
                    "only sources: leave out your own documents and pages",
                )
            try:
                repo = Commit(repo, ref).path
            except (GitError, OSError):
                return self.form(
                    request,
                    values,
                    f"{repository.strip()} is not a git repository with a commit {ref} on this machine",
                )
        chosen = name.strip() or RunRequest.slug(topic)
        try:
            request_ = RunRequest(
                name=chosen,
                topic=topic.strip(),
                reader=reader.strip(),
                budget=float(budget or 0),
                source=PaperSource(source),
                words=int(words) if words.strip() else None,
                urls=tuple(u.strip() for u in urls.splitlines() if u.strip()),
                goal=goal.strip() or None,
                repository=repo,
                commit=ref,
                stand_in=stand_in == "on",
            )
        except (ValidationError, ValueError) as error:
            return self.form(request, values, self.problem(error))
        if self._pipeline.exists(chosen):
            return self.form(request, values, f"a run named {chosen} exists already: choose another name")
        folder = self._runs / chosen
        if uploads:
            kept = [self.save(f, folder / self.UPLOADS) for f in uploads]
            request_ = request_.model_copy(update={"files": tuple(kept)})
        self._worker.submit(chosen, "finding sources", lambda: self._pipeline.start(request_, folder))
        return RedirectResponse(f"/runs/{chosen}", status_code=303)

    def plan(self, request: Request, words: str = "", budget: str = "") -> Response:
        count = int(words) if words.isdigit() and int(words) > 0 else self._policy.words
        limit = float(budget) if self.number(budget) else None
        return self.render(
            request,
            "_plan.html",
            steps=self.steps(count),
            expected=self._policy.expected(count),
            budget=limit,
            words=count,
        )

    def run(self, request: Request, name: str) -> Response:
        if not self._pipeline.exists(name) and self._worker.busy(name) is None:
            return self.missing(request, name)
        return self.render(request, "run.html", **self.context(name))

    def panel(self, request: Request, name: str) -> Response:
        if not self._pipeline.exists(name) and self._worker.busy(name) is None:
            return self.missing(request, name)
        return self.render(request, "_panel.html", **self.context(name))

    def moment(self, name: str) -> Response:
        """Where the run is, in one short line: a page left open at a pause asks this every few seconds and
        reloads when it changes, as when the run was answered from another tab (the user, 2026-12-11: a
        stale page still asked for the sources after they were approved)."""
        return PlainTextResponse(self.where(name))

    def where(self, name: str) -> str:
        if self._worker.busy(name) is not None:
            return "working"
        question = self._pipeline.waiting(name) if self._pipeline.exists(name) else None
        return f"waiting: {question.title}" if question is not None else "idle"

    def answer(
        self,
        name: str,
        choice: Annotated[str, Form()],
        budget: Annotated[str, Form()] = "",
        keep: Annotated[list[int] | None, Form()] = None,
        ticks: Annotated[int, Form()] = 0,
        own: Annotated[str, Form()] = "",
        change: Annotated[list[str] | None, Form()] = None,
        where: Annotated[list[str] | None, Form()] = None,
        passage: Annotated[list[str] | None, Form()] = None,
        title: Annotated[str | None, Form()] = None,
    ) -> Response:
        try:
            # a form with tick boxes says how many it showed; the unticked ones are left out
            kept = set(keep or ())
            drop = tuple(n for n in range(1, ticks + 1) if n not in kept)
            rows = self.changes(change or [], where or [], passage or [])
            given = Answer(
                choice=Choice(choice),
                budget=float(budget) if self.number(budget) else None,
                drop=drop,
                add=tuple(line.strip() for line in own.splitlines() if line.strip())
                + tuple(c.instruction() for c in rows),
                title=" ".join(title.split()) if title is not None else None,
            )
            self._pipeline.check(name, given)
            label = self.label(self._pipeline.view(name), given)
            self._worker.submit(name, label, lambda: self._pipeline.answer(name, given))
        except (ValueError, ValidationError) as error:
            self._notices[name] = self.problem(error)
        return RedirectResponse(f"/runs/{name}", status_code=303)

    @staticmethod
    def changes(texts: list[str], wheres: list[str], passages: list[str]) -> tuple[Change, ...]:
        """The publishing pause's rows of changes, one per change, each with where it applies; a row
        without words is left out."""
        rows = zip(texts, wheres + [""] * len(texts), passages + [""] * len(texts), strict=False)
        return tuple(
            Change(text=" ".join(t.split()), section=w.strip() or None, passage=" ".join(p.split()) or None)
            for t, w, p in rows
            if t.strip()
        )

    def files(self, name: str, files: Annotated[list[UploadFile], File()]) -> Response:
        """Papers fetched by hand, into the run's sources folder, under the names they came with."""
        view = self._pipeline.view(name)
        if view.run.stage is not Stage.SOURCES or view.question is None:
            self._notices[name] = "files can be added only while the run waits for its sources"
        else:
            kept = [self.save(f, view.run.sources).name for f in files if f.filename]
            self._notices[name] = f"added {', '.join(kept)}" if kept else "no file was chosen"
        return RedirectResponse(f"/runs/{name}", status_code=303)

    def remove(self, name: str, file: Annotated[str, Form()]) -> Response:
        """A source taken out of the run at its sources pause, kept aside to be put back."""
        try:
            self._pipeline.remove_source(name, file)
            self._notices[name] = f"removed {file}: the writers won't read it (put it back below)"
        except ValueError as error:
            self._notices[name] = self.problem(error)
        return RedirectResponse(f"/runs/{name}", status_code=303)

    def restore(self, name: str, file: Annotated[str, Form()]) -> Response:
        try:
            self._pipeline.restore_source(name, file)
            self._notices[name] = f"put back {file}"
        except ValueError as error:
            self._notices[name] = self.problem(error)
        return RedirectResponse(f"/runs/{name}", status_code=303)

    def document(self, request: Request, name: str) -> Response:
        run = self._pipeline.run(name)
        if run.document is None or not run.document.is_file():
            return self.missing(request, name)
        return HTMLResponse(self._renderer.render(run.document.read_text(), PageStage.note(run)))

    def earlier(self, request: Request, name: str, moment: str) -> Response:
        """The document as it was at a moment of the run's history, from the files kept there."""
        try:
            chosen = self._pipeline.moment(name, moment)
        except ValueError:
            return self.missing(request, name)
        document = chosen.run.document
        if document is None or not chosen.kept:
            return self.missing(request, name)
        path = RunFiles(chosen.run.folder).locate(moment, document)
        if not path.is_file():
            return self.missing(request, name)
        return HTMLResponse(self._renderer.render(path.read_text(), PageStage.note(chosen.run)))

    def resume(self, name: str, moment: str) -> Response:
        """The run continued from a moment of its history: a new version starts there, the old one is kept.
        The pause waits for the user, in a run started with the stand-in too: they went back to change
        something, and it would answer as before (it can still be handed the pause)."""
        try:
            if self._worker.busy(name) is not None:
                raise ValueError(f"{name} is working now: continue from another moment once it is done")
            chosen = self._pipeline.check_continue(name, moment)
            self._worker.submit(name, self.GOING_BACK, lambda: self._pipeline.continue_from(name, moment))
            self._notices[name] = f"continued from “{chosen.title}”: a new version starts here"
        except ValueError as error:
            self._notices[name] = self.problem(error)
        return RedirectResponse(f"/runs/{name}", status_code=303)

    def hand_over(self, name: str) -> Response:
        """The waiting pause handed back to the stand-in, for a run started with it: a pause it left to the
        user, or one it was answering when the studio stopped (twice on 2026-12-21: a restart of the Mac's
        session and a studio restarted to load a fix each left a publishing pause waiting)."""
        try:
            if self._worker.busy(name) is not None:
                raise ValueError(f"{name} is working now")
            question = self._pipeline.waiting(name)
            if question is None or not question.delegable or not self._pipeline.run(name).request.stand_in:
                raise ValueError("this pause is yours: the stand-in may not answer it")
            self._worker.submit(name, self.STAND_IN, lambda: self._pipeline.settle(name))
            self._notices[name] = "the stand-in is answering"
        except ValueError as error:
            self._notices[name] = self.problem(error)
        return RedirectResponse(f"/runs/{name}", status_code=303)

    def board(self) -> Response:
        return HTMLResponse(self.boards.page())

    # The board's data (read only)

    def projects(self) -> Response:
        return Response(self.boards.summaries().model_dump_json(), media_type="application/json")

    def state(self, project: str) -> Response:
        return self.json(self.boards.state(project))

    def detail(self, project: str, artifact: str) -> Response:
        return self.json(self.boards.detail(project, artifact))

    def watched(self) -> dict[str, Watched]:
        """The boards shown: the projects given, and every document run's once it has a configuration. Each
        run's folder is looked up once and its configuration read again only when the file changes: every row
        of the runs list asks for this, and reading every run's configuration for every row took 17 of the
        list's 18 seconds with 41 runs (2026-11-25)."""
        boards = dict(self._projects)
        for name in self._pipeline.runs():
            if name not in self._folders:
                self._folders[name] = self._pipeline.run(name).folder
            folder = self._folders[name]
            loaded = self._configs.load(folder / "project" / "project.yaml")
            if loaded is not None:
                boards[loaded.project] = Watched(config=loaded, board=folder / "board" / "blackboard.sqlite")
        return boards

    # Helpers

    def rows(self) -> list[dict[str, Any]]:
        names = self._pipeline.runs()
        return [self.context(n, row=True) for n in reversed(names)]  # the newest first

    def context(self, name: str, row: bool = False) -> dict[str, Any]:
        """What a run's page shows; for a row of the runs list (`row`), only what a row shows: its board, its
        history and its sources cost time on every row, and a row mustn't take the run page's notice."""
        view = self._pipeline.view(name) if self._pipeline.exists(name) else None
        busy = self.doing(view, self._worker.busy(name))
        error = self._worker.error(name)
        if view is not None and view.failure is not None:
            error = view.failure
        sourcing = (
            not row and view is not None and view.run.stage is Stage.SOURCES and view.question is not None
        )
        board = None
        if view is not None and not row:
            board = self.boards.read(Names.project(view.run), lambda m: m.summary())
        return {
            "name": name,
            "view": view,
            "busy": busy,
            "error": None if busy else error,
            "board": board,
            "status": self.status(view, busy, error),
            "moment": None if row else self.where(name),
            "notice": None if row else self._notices.pop(name, None),
            "sourcing": sourcing,
            "sources": [p.name for p in DocumentImport.files([view.run.sources])]
            if sourcing and view
            else [],
            "removed": self._pipeline.removed_sources(name) if sourcing else [],
            "titles": self._pipeline.source_titles(name) if sourcing else {},
            "share": self.share(view),
            "sections": self.sections(view) if not row else (),
            "timeline": self._pipeline.timeline(name) if view is not None and not busy and not row else None,
        }

    @staticmethod
    def sections(view: RunView | None) -> tuple[str, ...]:
        """The titles a change at the publishing pause can be placed in, from the document itself."""
        if view is None or view.question is None or not view.question.instructions:
            return ()
        document = view.run.document
        return (
            UserRevisions.titles(document.read_text()) if document is not None and document.is_file() else ()
        )

    def form(self, request: Request, values: dict[str, str], error: str | None) -> Response:
        words = int(values["words"]) if values.get("words", "").isdigit() else self._policy.words
        given = values.get("budget") or self.BUDGET
        return self.render(
            request,
            "new.html",
            values=values,
            error=error,
            sources=sorted(PaperSource, key=lambda s: s is not PaperSource.WIDE),  # the default first
            default_words=self._policy.words,
            default_budget=self.BUDGET,
            steps=self.steps(words),
            expected=self._policy.expected(words),
            budget=float(given) if self.number(given) else None,
            words=words,
            status_code=400 if error else 200,
        )

    def render(self, request: Request, template: str, status_code: int = 200, **context: Any) -> Response:
        """Every page gets the labels: the runs list shows a stage too, not only a run's own page."""
        # the stylesheet's address changes with the file, so a browser never keeps an old copy (2026-11-23: a
        # fixed layout still showed broken after a restart, from the browser's cache)
        styles = int((self.HERE / "static" / "studio.css").stat().st_mtime)
        scripts = int((self.HERE / "static" / "studio.js").stat().st_mtime)  # the same for the script
        labels = {"stages": self.STAGES, "choices": self.CHOICES, "styles": styles, "scripts": scripts}
        return self._templates.TemplateResponse(request, template, labels | context, status_code=status_code)

    def missing(self, request: Request, name: str) -> Response:
        return self.render(request, "missing.html", name=name, status_code=404)

    def steps(self, words: int) -> list[tuple[str, float]]:
        e = self._policy.estimates
        steps = [
            ("Plan the questions", e.scope),
            ("Find sources", e.find),
            ("Write", e.write(words)),
            ("Audit the citations", e.audit),
        ]
        if self._policy.review_rounds:
            review = self._policy.review_rounds * e.review(10) + e.audit
            steps.append(
                (f"Review ({self._policy.review_rounds} rounds), if needed, and a new audit", review)
            )
        return steps

    def label(self, view: RunView, answer: Answer) -> str:
        if answer.choice is Choice.STOP:
            return "stopping"
        if answer.choice is Choice.RETRY and view.failure is not None:
            return f"continuing from {view.failure.partition(':')[0]}"
        if view.run.stage is Stage.SCOPE:
            return "finding sources"
        if view.run.stage is Stage.SOURCES:
            return "searching for more sources" if answer.choice is Choice.SEARCH else "writing"
        if view.run.stage is Stage.PUBLISHING:
            return "making your changes" if answer.choice is Choice.REVISE else "making the page"
        if answer.choice is Choice.BUDGET and view.run.blocked is not None:
            return self.STEPS[view.run.blocked]
        return "working"

    # what the run is doing at each of the graph's steps
    STEPS: ClassVar[dict[str, str]] = {
        "scope": "planning the questions",
        "find": "finding sources",
        "search": "searching for more sources",
        "write": "writing",
        "audit": "auditing",
        "review": "reviewing",
        "checked": "the red team's look",
        "gather": "looking for what the changes need",
        "revise": "making the changes",
        "publish": "making the page",
    }
    GOING_BACK = "going back"
    STAND_IN = "the stand-in answering"

    @classmethod
    def doing(cls, view: RunView | None, label: str | None) -> str | None:
        """What a busy run does now, from the step it is at; the label its work started under where that says
        nothing. One answer sets off every step up to the next pause left to the user: with the stand-in the
        page said "Searching for more sources" through the writing, the audit and the review (the user,
        2026-12-24: "Why is it still finding more sources?")."""
        if label is None or view is None or label == cls.GOING_BACK:
            return label
        if view.question is not None and view.run.request.stand_in:
            return cls.STAND_IN
        return cls.STEPS.get(view.step or "", label)

    @staticmethod
    def status(view: RunView | None, busy: str | None, error: str | None) -> str:
        if busy is not None:
            return "working"
        if error is not None and (view is None or view.question is None):
            return "error"  # one that left a question open, as the stand-in's does, only waits for the user
        if view is None:
            return "working"
        if view.question is not None:
            return "waiting"
        return {Stage.PUBLISHED: "done", Stage.STOPPED: "stopped"}.get(view.run.stage, "working")

    @staticmethod
    def share(view: RunView | None) -> float:
        if view is None or view.run.request.budget <= 0:
            return 0.0
        return min(view.spent / view.run.request.budget, 1.0)

    @staticmethod
    def save(upload: UploadFile, folder: Path) -> Path:
        """Under the name it came with, the folder part dropped: never a made-up name."""
        name = Path(upload.filename or "").name
        if not name or name.startswith("."):
            raise ValueError(f"not a file name: {upload.filename!r}")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(upload.file.read())
        return path

    @staticmethod
    def number(text: str) -> bool:
        try:
            return float(text) > 0
        except ValueError:
            return False

    @staticmethod
    def problem(error: Exception) -> str:
        if isinstance(error, ValidationError):
            return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'value'}: {e['msg']}" for e in error.errors())
        return str(error)

    @staticmethod
    def prose(text: str) -> Markup:
        """A question's details (the reading list is Markdown) as HTML; titles from a search are data, so any
        HTML in the text is escaped first."""
        return Markup(markdown.markdown(html.escape(text, quote=False)))

    @staticmethod
    def usd(value: float) -> str:
        return f"${value:.2f}"

    @staticmethod
    def json(model: Summary | Any | None) -> Response:
        if model is None:
            return JSONResponse({"detail": "not found"}, status_code=404)
        return Response(model.model_dump_json(), media_type="application/json")
