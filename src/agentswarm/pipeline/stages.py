"""The stages of a document run, as plain classes over the existing parts (the finder, the document project,
the citation audit, the page). The graph (graph.py) only orders them and pauses for the user; each stage here
has a Protocol so the graph can be tested with fakes."""

import asyncio
import json
import math
import shutil
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import yaml
from pydantic import BaseModel, ConfigDict

from agentswarm.control.escalations import Escalations
from agentswarm.control.limits import SharedSpend
from agentswarm.control.stand_in import Pause, StandIn, StandInReply
from agentswarm.core.clock import SystemClock
from agentswarm.core.config import ProjectConfig, SpendLimits, TutorialTarget
from agentswarm.core.domain import ArtifactId, Level, Resolution, Usage
from agentswarm.evaluation.citations import AuditRecord, Change, CitationAudit, Support
from agentswarm.evaluation.documents import DocumentAssembly, DocumentImport, SourceParts, SourceText
from agentswarm.evaluation.material import MaterialPlanner, MaterialRequest
from agentswarm.evaluation.papers import (
    Catalogue,
    Found,
    OpenAlexSearch,
    PaperFinder,
    ReadingFolder,
    WebPage,
)
from agentswarm.evaluation.redteam import (
    DocumentAttack,
    DocumentRedTeam,
    Finding,
    FlawKind,
    RedTeamReport,
    SourceCheck,
)
from agentswarm.evaluation.repository import RepositorySources, Snapshot
from agentswarm.llm.models import ChatModels
from agentswarm.llm.workers import LangChainWorkers, Worker
from agentswarm.pipeline.page import PageRenderer
from agentswarm.pipeline.policy import Policy
from agentswarm.pipeline.run import AuditResult, Choice, DocumentRun, Material, Revision, RunRequest
from agentswarm.project import Project, ProjectServices
from agentswarm.teams.catalog import TeamCatalog
from agentswarm.teams.revisions import Change as UserChange
from agentswarm.teams.revisions import Supply, UserRevisions
from agentswarm.workspace.view import LevelFolders


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Written(Frozen):
    """What a writing (or review) stage left: the document, and the sections that failed their checks."""

    document: Path | None
    sections: int
    failed: tuple[str, ...]  # one line per failed section: its task and why
    held: str | None = None  # why it stopped short: a budget or a machine-wide limit refused more work
    unplaced: tuple[
        str, ...
    ] = ()  # the user's changes no section holds (a finding on the references): not made


class Sources(Protocol):
    def scope(self, run: DocumentRun, policy: Policy) -> tuple[str, ...]:
        """The questions the document should answer, for the user to approve before anything is searched."""
        ...

    def find(self, run: DocumentRun, policy: Policy) -> str:
        """Fills run.sources and returns the reading list for the user to approve."""
        ...

    def more(self, run: DocumentRun, policy: Policy, asked: tuple[str, ...], by: str) -> str:
        """Searches for what was asked at the sources pause, adds what fits, and returns the new list."""
        ...

    def gather(self, run: DocumentRun, policy: Policy, revision: Revision, by: str) -> Revision:
        """The changes with the material they need that no source holds, searched for and added."""
        ...


class Writing(Protocol):
    def write(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written: ...

    def settle(self, run: DocumentRun, choice: Choice) -> None:
        """Applies the user's choice (retry, accept, drop) to every failed section."""
        ...


class Checking(Protocol):
    def audit(self, run: DocumentRun, policy: Policy) -> AuditResult: ...

    def review(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written: ...

    def attack(self, run: DocumentRun, policy: Policy) -> RedTeamReport:
        """The red team on the finished document, for the user at the publishing pause."""
        ...

    def revise(self, run: DocumentRun, policy: Policy, budget_left: float, revision: Revision) -> Written:
        """One round of the changes the user asked for, by the section writers."""
        ...


class Publishing(Protocol):
    def publish(self, run: DocumentRun, policy: Policy) -> Path:
        """The page, beside the run."""
        ...


class Spending(Protocol):
    def spent(self, run: DocumentRun) -> float:
        """What the run has cost so far, every stage and every day together."""
        ...


class Names:
    """The names a run's spend is recorded under: its finder, and its document project."""

    @staticmethod
    def finder(run: DocumentRun) -> str:
        return f"run-{run.request.name}"

    @staticmethod
    def project(run: DocumentRun) -> str:
        return f"doc-{run.request.name}"


class MeteredModel:
    """A model of the document template (the finder's, by default), its spend recorded in the machine's ledger
    under the name given: a run's, or a command's outside every run."""

    MODEL = "planner"  # a strong model: the choice of sources shapes the whole document

    def __init__(
        self,
        record_as: str,
        model: str | None = None,
        temperature: float | None = None,
        calls: int = 1,
    ) -> None:
        self._record_as = record_as
        self._model = model or self.MODEL
        self._temperature = temperature  # None: the template's
        self._calls = calls  # model calls a worker may make: more than one only where it uses tools
        self.spent = 0.0

    def worker(self) -> Worker:
        models = DocumentImport.models()
        if self._temperature is not None:
            models[self._model] = models[self._model].model_copy(update={"temperature": self._temperature})
        model = models[self._model]
        limits = SpendLimits.load()
        shared = SharedSpend(limits, SystemClock()) if limits is not None else None

        def meter(usage: Usage) -> None:
            usd = model.usd_per_million.usd_of(usage) if model.usd_per_million is not None else 0.0
            self.spent += usd
            if shared is not None:
                shared.record(self._record_as, model.account, usd)

        return LangChainWorkers(ChatModels(models)).worker(self._model, self._calls, meter)


class SourceStage:
    """The finder, or the user's own files: everything the document may draw on, in run.sources."""

    def scope(self, run: DocumentRun, policy: Policy) -> tuple[str, ...]:
        """The search plan's threads, planned on their own: the same questions the search will cover."""
        planned = asyncio.run(self.finder(run).plan(run.request.topic, run.request.reader))
        return tuple(planned.threads)

    @staticmethod
    def finder(run: DocumentRun) -> PaperFinder:
        request = run.request
        return PaperFinder(
            MeteredModel(Names.finder(run)).worker(),
            request.source.search(),
            request.source.queries,
            brief=request.goal or "",
            reader=SourceText(),
            threads=run.questions,
            originals=request.source.originals(SourceText()),
        )

    def find(self, run: DocumentRun, policy: Policy) -> str:
        request = run.request
        run.sources.mkdir(parents=True, exist_ok=True)
        if request.repository is not None:  # a tutorial from a repository: its files, nothing is searched
            return RepositorySources(request.repository, request.commit).write(run.sources).render()
        if request.files:  # the user's own documents: given, nothing is searched
            for path in request.files:
                shutil.copy2(path.expanduser(), run.sources / path.name)
            return "your own files: " + ", ".join(p.name for p in request.files)
        found = asyncio.run(self.finder(run).find(request.topic, request.reader, policy.papers, run.sources))
        named: list[Found] = []
        searched = {f.paper.page.rstrip("/") for f in found.papers}
        for url in request.urls:
            if url.rstrip("/") in searched:  # the search found it too: one copy (lean-agents-why, 2026-11-21)
                continue
            try:
                page, data = WebPage(OpenAlexSearch()).record(url)
            except OSError:
                continue
            (run.sources / page.download_name).write_bytes(data)
            named.append(
                Found(paper=page, why="Named by the user as a starting source.", file=page.download_name)
            )
        if named:
            found = found.model_copy(update={"papers": (*found.papers, *named)})
            found.save(run.sources)
        return found.render()

    def more(self, run: DocumentRun, policy: Policy, asked: tuple[str, ...], by: str) -> str:
        request = run.request
        found = asyncio.run(self.finder(run).more(request.topic, request.reader, asked, by, run.sources))
        return found.render()

    def gather(self, run: DocumentRun, policy: Policy, revision: Revision, by: str) -> Revision:
        """Each thing the changes need is searched for on its own, so what is found goes to the sections that
        lacked it. An instruction that named no place goes to the first of them, not to every section."""
        request = run.request
        if request.files or request.repository is not None or run.document is None:
            return revision  # the user's own documents, or a repository's: nothing is searched
        document = run.document.read_text()
        titles = UserRevisions.titles(document)
        listed = ReadingFolder.load(run.sources)
        changes = [f"{f.where}: {f.flaw} Suggested: {f.fix}" for f in revision.findings]
        needs = asyncio.run(
            MaterialPlanner(MeteredModel(Names.finder(run)).worker()).plan(
                MaterialRequest(
                    topic=request.topic,
                    reader=request.reader,
                    changes=(*changes, *revision.instructions),
                    sections=titles,
                    sources=tuple(f.paper.title for f in listed.papers if f.file) if listed else (),
                    sought=run.sought,
                    document=document,
                )
            )
        )
        instructions = list(revision.instructions)
        material: list[Material] = []
        for need in needs:
            found = asyncio.run(
                self.finder(run).more(
                    request.topic, request.reader, need.searches, by, run.sources, check=False
                )
            )
            files = found.rounds[-1].added
            material += [Material(section=s, lacks=need.lacks, files=files) for s in need.sections]
            for n in need.changes:
                at = n - 1 - len(changes)
                if at >= 0 and UserRevisions.anywhere(instructions[at], titles):
                    placed = UserChange(text=instructions[at], section=need.sections[0])
                    instructions[at] = placed.instruction()
        return revision.model_copy(update={"instructions": tuple(instructions), "material": tuple(material)})


class ProjectStage:
    """The document project the sources become: written by the briefer and the section writers, reviewed and
    audited on the same board."""

    MAX_ROUNDS = 300
    REVIEW = "project-review.yaml"

    def __init__(
        self,
        spending: Spending,
        catalog: TeamCatalog | None = None,
        works: Catalogue | None = None,  # where the sources' authors are looked up; None: not looked up
    ) -> None:
        self._spending = spending
        self._catalog = catalog or TeamCatalog.standard()
        self._works = works

    def config(self, run: DocumentRun, policy: Policy, budget_left: float) -> Path:
        path = run.project / "project.yaml"
        if not path.is_file():
            DocumentImport.refresh(run.sources)  # papers fetched by hand find their records
            DocumentImport(
                DocumentImport.files([run.sources]),
                run.folder,
                policy.brief(run.request, run.questions),
                (),
                run.request.words or policy.words,
                (),  # reviews come later, by the policy
                False,  # the user approved the sources; the brief isn't another pause
                budget_left,
                "project",
                Names.project(run),
                policy.passages,
            ).write()
            snapshot = Snapshot.load(run.sources)
            if snapshot is not None:
                self.tutorial(path, snapshot)
        else:
            self.relimit(path)
        return path

    @staticmethod
    def relimit(path: Path) -> None:
        """The template's output limits for a project written before they were raised, so a run stopped by a
        limit too low goes on under the new one (ai-regulation-2, 2026-12-22: 32 sources, and the brief broke
        off at 16,384 tokens)."""
        config: dict[str, Any] = yaml.safe_load(path.read_text())
        raised = False
        for name, model in DocumentImport.models().items():
            held = config["models"].get(name)
            if held is not None and (held.get("max_tokens") or 0) < (model.max_tokens or 0):
                held["max_tokens"] = model.max_tokens
                raised = True
        if raised:
            path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True))

    TUTORIAL = "tutorial"  # the check's name in a tutorial's project
    CONVENTIONS = (
        "The document is a tutorial for the repository in sources/: its shell and Python code blocks are "
        "run, in order, from the repository's root in a clean sandbox with the network on and no API keys, "
        "and a change that makes fewer of them pass is refused. Write blocks that run as given; put the line "
        "`<!-- not run: why -->` just above a block the sandbox can't run (an API key, a GPU, a service), "
        "and label output and file contents as `text` or their language, not as shell."
    )

    @classmethod
    def tutorial(cls, path: Path, snapshot: Snapshot) -> None:
        """A tutorial's project: its code blocks are a hard check for the writers and the gate, a ratchet
        against the top level (docs/design/repo-tutorial.md, step 3)."""
        config: dict[str, Any] = yaml.safe_load(path.read_text())
        target = TutorialTarget(
            repository=snapshot.repository, commit=snapshot.commit, level=Level(config["levels"][-1])
        )
        config["checks"][cls.TUTORIAL] = {"tutorial": target.model_dump(mode="json", exclude_defaults=True)}
        for team in config["teams"]:
            team["checks"] = [*team.get("checks", []), cls.TUTORIAL]
            team["constraints"] = [*team.get("constraints", []), cls.CONVENTIONS]
        for gate in config["gates"]:
            gate["hard_checks"] = [*gate.get("hard_checks", []), cls.TUTORIAL]
        path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True))

    def write(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written:
        return self.run(run, self.capped(self.config(run, policy, budget_left), run, budget_left))

    def review(self, run: DocumentRun, policy: Policy, budget_left: float) -> Written:
        return self.run(run, self.capped(self.reviewing(run, policy, budget_left), run, budget_left))

    def reviewing(self, run: DocumentRun, policy: Policy, budget_left: float) -> Path:
        """The writing's configuration with a review of every cited statement added: a cheap model checks each
        against its cited part (the review A/B, 2026-11-09: 19 of 23 problems caught for $0.16, against 5 of
        23 for $0.20 by the facts reviewer on GPT-6.1 Sol; docs/design/documents.md)."""
        config: dict[str, Any] = yaml.safe_load(self.config(run, policy, budget_left).read_text())
        short = bool(run.audits) and run.audits[-1].share < policy.review_threshold
        config["review"] = {
            # The reader perspective, always: what the intended reader couldn't follow, across the whole
            # document (round 0 of the benchmark: 24 of 35 judged flaws were unclear passages or repetition)
            "model": "haiku55",
            "referee": "referee",
            "finding_referee": "referee-fast",  # reasoning off for findings (docs/design/self-correction.md)
            # the document's red team every round (docs/design/outer-loop.md: precise, about $0.04 a round)
            "perspectives": [
                "reader",
                "whole",
                *(["claims"] if short else []),
                *(["runs"] if self.TUTORIAL in config["checks"] else []),
            ],
            **({"runs": self.TUTORIAL} if self.TUTORIAL in config["checks"] else {}),
            "claims": {"model": "haiku55"},
            "whole": {"model": RedTeamStage.MODEL},
            "quiet_rounds": 1,
            "max_rounds": policy.review_rounds,
        }
        path = run.project / self.REVIEW
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        return path

    def attack(self, run: DocumentRun, policy: Policy) -> RedTeamReport:
        """The red team's look, its findings that a statement is false checked against the statement's source
        by the audit's referee (SourceCheck): only those the source doesn't support are shown."""
        report = RedTeamStage().attack(run, policy)
        if not any(f.fact for f in report.shown):
            return report
        config = self.checking(run)
        project = Project.open(config, run.board, ProjectServices(teams=self._catalog))
        try:
            referee = config.review.referee if config.review is not None else "referee"
            audit = CitationAudit(self.level(run, config), project.worker(referee, self.AUDIT))
            return asyncio.run(SourceCheck(audit).check(report))
        finally:
            project.close()

    def revise(self, run: DocumentRun, policy: Policy, budget_left: float, revision: Revision) -> Written:
        """The user's changes as revision tasks, one a section, made by the writers on the same board; the
        review's configuration when there was a review, its rounds done, so no reviewer starts again."""
        reviewed = run.project / self.REVIEW
        path = reviewed if reviewed.is_file() else self.config(run, policy, budget_left)
        unplaced: list[str] = []

        def ask(project: Project) -> None:
            config = project.config
            folder = config.review.sections if config.review is not None else "sections"
            brief = config.review.brief if config.review is not None else "docs/brief.md"
            supplies = self.supply(project, run, revision.material)
            level = self.level(run, config)
            if AuditRecord.load(run.board) is None:  # audited before records were kept: its text at least
                AuditRecord(statements=tuple(s for _, s in CitationAudit.cited(level))).save(run.board)
            texts = {f"{folder}/{p.name}": p.read_text() for p in sorted((level / folder).glob("*.md"))}
            placement = UserRevisions.place(revision.instructions, revision.findings, texts, supplies)
            UserRevisions(project.board, project.create_artifact, brief).create(placement)
            unplaced.extend(f"{f.where}: {f.flaw}" for f in placement.unplaced)

        written = self.run(run, self.capped(path, run, budget_left), ask)
        return written.model_copy(update={"unplaced": tuple(unplaced)})

    PARTS = 4  # parts of a new source its section's writer is given: about 16,000 words

    @classmethod
    def supply(cls, project: Project, run: DocumentRun, material: Sequence[Material]) -> tuple[Supply, ...]:
        """The sources found for the changes brought into the project: their parts and references committed on
        the base level, where the writers, the checks and the audit read them. Nothing is written twice, so a
        round tried again after a crash or a limit finds them there."""
        folder = ReadingFolder.load(run.sources)
        found = {f.file: f.paper for f in folder.papers if f.file is not None} if folder is not None else {}
        others = {
            SourceText.slug(p.stem, SourceText.NAME)
            for p in DocumentImport.files([run.sources])
            if all(p.name not in m.files for m in material)
        }
        supplies: list[Supply] = []
        level = project.repository.checkout_level(project.config.levels.base)
        try:
            here = set(level.files())
            listed = DocumentAssembly.references(level.path / DocumentAssembly.REFERENCES)
            # written again from the sources' records: a name or title put right since reaches the document
            records = {SourceText.slug(Path(f).stem, SourceText.NAME): p for f, p in found.items()}
            references = [
                records[r.document].reference(r.document) if r.document in records else r for r in listed
            ]
            for m in material:
                names: list[str] = []
                for file in m.files:
                    path = run.sources / file
                    name = SourceText.slug(path.stem, SourceText.NAME)
                    if name in others:
                        name += "-new"
                    parts = SourceParts.split(name, path.stem, SourceText.read(path))
                    for part, text in parts:
                        if f"sources/{part}.md" not in here:
                            level.write(f"sources/{part}.md", text)
                    if file in found and all(r.document != name for r in references):
                        references.append(found[file].reference(name))
                    names += SourceParts.best(parts, m.lacks, cls.PARTS)
                if names:
                    supplies.append(Supply(section=m.section, lacks=m.lacks, sources=tuple(names)))
            if references != listed:
                level.write(
                    DocumentAssembly.REFERENCES,
                    json.dumps([r.model_dump() for r in references], indent=1) + "\n",
                )
            if level.has_changes():
                level.commit(f"sources: {len({f for m in material for f in m.files})} found for the changes")
        finally:
            level.remove()
        return tuple(supplies)

    def capped(self, path: Path, run: DocumentRun, budget_left: float) -> Path:
        """The project's own budget set to what the run has left: the project counts its spend per day, so
        its cap is what it spent today plus the rest of the run's budget."""
        config: dict[str, Any] = yaml.safe_load(path.read_text())
        today = self.today(run)
        config["budgets"] = {**config.get("budgets", {}), "usd_per_day": round(today + budget_left, 4)}
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        return path

    def checking(self, run: DocumentRun) -> ProjectConfig:
        """The project's configuration for the audit and the red team's source check, capped to what the run
        has left now: they read the cap the writing set, so a budget raised later stopped the audit after the
        revision it paid for (local-coding-models, 2026-11-27: "won't fit ($5.59 of $5.62 ...)" at $5.98 of
        $7.00)."""
        left = max(run.request.budget - self._spending.spent(run), 0.0)
        return ProjectConfig.load(self.capped(run.project / "project.yaml", run, left), hosted=True)

    def today(self, run: DocumentRun) -> float:
        limits = SpendLimits.load()
        if limits is None:
            return 0.0
        shared = SharedSpend(limits, SystemClock())
        try:
            return shared.spent_today_by(Names.project(run))
        finally:
            shared.close()

    @staticmethod
    def level(run: DocumentRun, config: ProjectConfig) -> Path:
        """The base level's files as a plain folder, copied fresh from the board's repository: the sections
        live on its branches, and the first real run assembled and audited an empty folder instead."""
        LevelFolders(run.board / "repo", run.board, config.levels).write()
        return run.board / "levels" / config.levels.base

    def validate(self, path: Path) -> None:
        """Every team and judge the configuration names is one this stage can build."""
        Project.validate(ProjectConfig.load(path, hosted=True), ProjectServices(teams=self._catalog))

    def run(self, run: DocumentRun, path: Path, before: Callable[[Project], None] | None = None) -> Written:
        config = ProjectConfig.load(path, hosted=True)
        project = Project.open(config, run.board, ProjectServices(teams=self._catalog))
        try:
            if before is not None:
                before(project)
            asyncio.run(project.run_until_idle(self.MAX_ROUNDS))
            level = self.level(run, config)
            if self._works is not None:
                DocumentImport.credit(run.sources, self._works)
            document = DocumentAssembly.write(
                level, run.board / "document.md", DocumentImport.recorded(run.sources)
            )
            failed = tuple(
                f"{e.artifact}: {e.reason.splitlines()[-1]}" for e in Escalations(project.board, None).open()
            )
            sections = len(list((level / "sections").glob("*.md")))
            held = project.held()
        finally:
            project.close()
        return Written(document=document, sections=sections, failed=failed, held=held)

    def settle(self, run: DocumentRun, choice: Choice) -> None:
        config = ProjectConfig.load(run.project / "project.yaml", hosted=True)
        project = Project.open(config, run.board, ProjectServices(teams=self._catalog))
        try:
            queue = Escalations(project.board, None)
            for escalation in queue.open():
                queue.resolve(
                    ArtifactId(escalation.artifact), Resolution(choice.value), "the user's choice in the run"
                )
        finally:
            project.close()

    AUDIT = "citation-audit"  # as the audit's spend is recorded

    def audit(self, run: DocumentRun, policy: Policy) -> AuditResult:
        config = self.checking(run)
        project = Project.open(config, run.board, ProjectServices(teams=self._catalog))
        try:
            referee = config.review.referee if config.review is not None else "referee"
            level = self.level(run, config)
            audit = CitationAudit(level, project.worker(referee, self.AUDIT))
            seed = policy.audit_seed + run.reviews + run.revisions
            record = AuditRecord.load(run.board)
            if run.revisions and run.audits and record is not None:
                change, record = asyncio.run(audit.change(record, policy.audit_sample, seed))
                record.save(run.board)
                moved = self.moved(run.audits[-1], change)
                return moved.model_copy(update={"lacking": self.lacking(record, audit.statements(), level)})
            results = asyncio.run(audit.audit(audit.sample(policy.audit_sample, seed)))
            record = AuditRecord().after([s for _, s in audit.statements()], results)
            record.save(run.board)
            lacking = self.lacking(record, audit.statements(), level)
        finally:
            project.close()
        return AuditResult(
            supported=sum(r.support is Support.SUPPORTED for r in results),
            partly=sum(r.support is Support.PARTLY for r in results),
            unsupported=sum(r.support is Support.UNSUPPORTED for r in results),
            unruled=sum(r.support is None for r in results),
            lacking=lacking,
        )

    @staticmethod
    def lacking(
        record: AuditRecord, statements: Sequence[tuple[str, str]], level: Path
    ) -> tuple[Finding, ...]:
        """The statements short of full support as findings, each placed at its section, so a round of changes
        fixes those and not "whatever lacks support" (2026-12-21: the stand-in said twice that the pause
        didn't name them, and the round it asked for left as many behind)."""
        files = {statement: file for file, statement in statements}
        found: list[Finding] = []
        for statement, support, reason in record.lacking():
            text = (level / "sections" / files[statement]).read_text()
            how = "only partly supports" if support is Support.PARTLY else "doesn't support"
            found.append(
                Finding(
                    where=UserRevisions.title(text) or files[statement],
                    evidence=statement,
                    flaw=f"The cited source {how} this statement: {' '.join(reason.split())}",
                    fix="State only what the cited source says, or cite the source that says the rest, or "
                    "cut what no source says.",
                    kind=FlawKind.REVISE,
                    fact=True,
                )
            )
        return tuple(found)

    @staticmethod
    def moved(last: AuditResult, change: Change) -> AuditResult:
        """The audit after a round of changes: the last one's share, moved by what changed."""
        added, replaced = change.added, change.replaced
        return AuditResult(
            supported=added.count(Support.SUPPORTED),
            partly=added.count(Support.PARTLY),
            unsupported=added.count(Support.UNSUPPORTED),
            unruled=added.count(None),
            moved=change.share(last.share),
            error=math.hypot(last.error, change.error),
            summary=f"the last audit's {last.share:.0%}, moved by what changed. New or changed: "
            f"{added.size}, of {len(added.rulings)} checked {added.count(Support.SUPPORTED)} hold up; "
            f"replaced or removed: {replaced.size}, of {len(replaced.rulings)} checked "
            f"{replaced.count(Support.SUPPORTED)} held up",
        )


class LedgerSpending:
    """The run's cost from the machine's ledger: its finder and its document project, every day."""

    def spent(self, run: DocumentRun) -> float:
        limits = SpendLimits.load()
        if limits is None:
            return 0.0
        shared = SharedSpend(limits, SystemClock())
        try:
            return shared.spent_by([Names.finder(run), Names.project(run)])
        finally:
            shared.close()


class PageStage:
    """The document as a page beside the run, once it is approved. The program never touches the homepage
    (the user, 2026-11-02: "I don't want the coupling to the homepage"); updating it is a separate job."""

    def __init__(self, renderer: PageRenderer | None = None, works: Catalogue | None = None) -> None:
        self._renderer = renderer or PageRenderer()
        self._works = works  # as ProjectStage's

    def publish(self, run: DocumentRun, policy: Policy) -> Path:
        assert run.document is not None
        if self._works is not None:
            DocumentImport.credit(run.sources, self._works)
        self.reassemble(run)
        if run.title is not None:
            self.retitle(run.document, run.title)
        return self._renderer.write(run.document, run.folder / "page.html", self.note(run))

    @staticmethod
    def reassemble(run: DocumentRun) -> None:
        """The document put together again from its sections, so its references are the sources' records as
        they are now: a record corrected at the last pause reached the page only through one more paid round
        of changes (numerical-computing, 2026-12-25). The writers' text is the same."""
        config = run.project / "project.yaml"
        if run.document is None or not config.is_file():
            return
        level = run.board / "levels" / ProjectConfig.load(config, hosted=True).levels.base
        DocumentAssembly.write(level, run.document, DocumentImport.recorded(run.sources))

    @staticmethod
    def retitle(document: Path, title: str) -> None:
        """The document's first heading replaced by the user's title; the writers' text is left as it is."""
        first, _, rest = document.read_text().partition("\n")
        body = rest if first.startswith("# ") else f"{first}\n{rest}"
        document.write_text(f"# {' '.join(title.split())}\n{body}")

    @staticmethod
    def note(run: DocumentRun) -> str:
        audit = run.audits[-1] if run.audits else None
        rounds = f"{run.reviews} round{'s' if run.reviews != 1 else ''}"
        checked = (
            f" After {rounds} of fact review, a sampled audit found {audit.share:.0%} of cited statements "
            "fully supported by their source."
            if audit is not None
            else " Its citations were not audited."
        )
        return (
            f"Written by AgentSwarm on {date.today():%d %B %Y} for {run.request.reader}, from sources it "
            f"found and the user approved (listed under References).{checked} Not reviewed by an expert: "
            "read it as a guide to its sources, not a substitute for them. "
            '<a href="/work/agentswarm">About AgentSwarm</a>.'
        )


class RedTeamStage:
    """The document's red team on a finished run (docs/design/outer-loop.md, step 1); its spend is the run's.
    Its findings are shown at the publishing pause, for the user to keep or untick; `agentswarm red-team`
    runs it by hand on any run."""

    MODEL = "redteam"

    def attack(self, run: DocumentRun, policy: Policy) -> RedTeamReport:
        if run.document is None or not run.document.is_file():
            raise ValueError(f"{run.request.name} has no document yet")
        request = DocumentAttack(
            today=SystemClock().now().date().isoformat(),
            reader=run.request.reader,
            brief=policy.brief(run.request, run.questions),
            words=run.request.words or policy.words,
            sources=tuple(p.name for p in DocumentImport.files([run.sources])),
            document=run.document.read_text(),
        )
        worker = MeteredModel(Names.project(run), self.MODEL).worker()
        return asyncio.run(DocumentRedTeam(worker).attack(request))


class StandInLeft(ValueError):
    """The stand-in didn't answer a pause it was handed: it waits for the user, and the page says why."""


class StandIns(Protocol):
    """A stand-in for the user at a run's pauses (control/stand_in.py)."""

    @property
    def model(self) -> str: ...

    def answer(self, run: DocumentRun, pause: Pause) -> StandInReply: ...


class StandInStage:
    """The stand-in on a strong model of another family than the writers' and the red team's, its spend the
    run's; it reads the run's folder, nothing outside it."""

    MODEL = "planner"
    # model calls for one answer: to list, search and read some sources, then answer. It had 1, so it never
    # read what it listed ("a call limit stopped this check", data-for-ai, 2026-12-17)
    CALLS = 16

    @property
    def model(self) -> str:
        return DocumentImport.models()[self.MODEL].model

    def answer(self, run: DocumentRun, pause: Pause) -> StandInReply:
        worker = MeteredModel(Names.project(run), self.MODEL, calls=self.CALLS).worker()
        return asyncio.run(StandIn(worker).answer(self.goal(run.request), pause, run.folder, SourceText()))

    @staticmethod
    def goal(request: RunRequest) -> str:
        """What the document is for, and the date: bans in force for three weeks passed as "not yet
        applicable" with nobody at the pause told what day it was (ai-regulation-2, 2026-12-23)."""
        goal = f"A document on: {request.topic}\nFor: {request.reader}"
        goal += f"\nThe brief, in the owner's words: {request.goal}" if request.goal else ""
        return (
            f"{goal}\nToday is {SystemClock().now().date().isoformat()}: what the document says has "
            "happened, applies or is still to come must be right on that day."
        )


class Stages:
    """Every stage a run needs, injected into the graph."""

    def __init__(
        self,
        sources: Sources,
        writing: Writing,
        checking: Checking,
        publishing: Publishing,
        spending: Spending,
        stand_in: StandIns | None = None,
    ) -> None:
        self.sources = sources
        self.writing = writing
        self.checking = checking
        self.publishing = publishing
        self.spending = spending
        self.stand_in = stand_in

    @classmethod
    def real(cls) -> "Stages":
        spending = LedgerSpending()
        works = OpenAlexSearch()
        project = ProjectStage(spending, works=works)
        return cls(SourceStage(), project, project, PageStage(works=works), spending, StandInStage())
