# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
# pyright: reportMissingTypeStubs=false
"""The document run as a LangGraph graph (the user's choice, 2026-11-01: a learning goal, and the tool made
for a fixed workflow that pauses for a person). The graph only orders the stages and pauses; every stage is a
plain class in stages.py. Its checkpointer keeps each run in SQLite between the user's commands, so a run
waits for an approval for as long as it takes and survives a restart.

    scope -> approve questions -> find -> approve sources -> write -> (decide on failed sections) -> audit ->
    (review -> audit) -> checked (the red team's look) -> approve publishing -> (gather -> revise -> audit ->
    checked -> approve publishing ...) -> publish

A change that needs what no source holds sets off its own search (gather), and only the sections it concerns
are rewritten (goal 16).

A tutorial from a repository starts at find: its questions would be planned before the code is read.

Before a paid stage, the run's spend so far and the stage's expected cost are checked against the budget; a
stage that wouldn't fit pauses the run for the user to raise the budget or stop.
"""

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from agentswarm.control.stand_in import Pause, PauseChoice
from agentswarm.evaluation.documents import DocumentImport
from agentswarm.evaluation.papers import ReadingFolder
from agentswarm.evaluation.redteam import Finding, FlawKind, ReferenceCheck
from agentswarm.llm.workers import WorkerError
from agentswarm.pipeline.history import Checkpoint, History, Moment, RunFiles, Timeline
from agentswarm.pipeline.policy import Policy
from agentswarm.pipeline.run import (
    Answer,
    AuditResult,
    Choice,
    DocumentRun,
    Question,
    Revision,
    RunRequest,
    RunView,
    Stage,
    Working,
)
from agentswarm.pipeline.stages import Stages, StandInLeft, StandIns
from agentswarm.teams.revisions import UserRevisions

type Update = dict[str, Any]


class DocumentPipeline:
    # oldest first by the run's latest step (checkpoint ids grow with time); the studio lists the newest first
    # (by name, a run started today sat far down the list, 2026-11-25)
    THREADS = "SELECT thread_id FROM checkpoints GROUP BY thread_id ORDER BY MAX(checkpoint_id)"
    SOURCES_QUESTION = "Approve the sources"
    SCOPE_QUESTION = "Approve the questions"
    PUBLISHING_QUESTION = "Approve publishing"
    # Our types in a saved run, named for the checkpointer's serializer (it warns about, and will refuse,
    # types it wasn't told about)
    SAVED: ClassVar[list[tuple[str, str]]] = [
        ("agentswarm.evaluation.papers", "PaperSource"),
        ("agentswarm.evaluation.redteam", "Finding"),
        ("agentswarm.evaluation.redteam", "FlawKind"),
        *(
            (
                "agentswarm.pipeline.run",
                name,
            )
            for name in (
                "RunRequest",
                "Stage",
                "Choice",
                "Answer",
                "AuditResult",
                "DocumentRun",
                "Material",
                "Question",
                "Revision",
            )
        ),
    ]

    def __init__(self, stages: Stages, policy: Policy, checkpoints: sqlite3.Connection) -> None:
        self._stages = stages
        self._policy = policy
        self._db = checkpoints
        self._saver = SqliteSaver(checkpoints, serde=JsonPlusSerializer(allowed_msgpack_modules=self.SAVED))
        self._graph = self.build().compile(checkpointer=self._saver)

    def policy(self, run: DocumentRun) -> Policy:
        """The run's own policy file when it was started with one, else the default: `approve` reloaded the
        default, so a comparison's policy was dropped after the first pause (moe-systems-3, 2026-11-22)."""
        return Policy.load(run.request.policy) if run.request.policy is not None else self._policy

    @classmethod
    def open(cls, stages: Stages, policy: Policy, path: Path) -> "DocumentPipeline":
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(stages, policy, sqlite3.connect(str(path), check_same_thread=False))

    # The graph

    NODES: ClassVar[tuple[str, ...]] = (
        "scope",
        "approve_scope",
        "find",
        "approve_sources",
        "search",
        "write",
        "decide",
        "audit",
        "review",
        "checked",
        "approve_publishing",
        "gather",
        "revise",
        "publish",
        "budget",
    )

    def build(self) -> StateGraph[DocumentRun]:
        graph = StateGraph(DocumentRun)
        for name in self.NODES:
            graph.add_node(name, getattr(self, name))
        graph.add_conditional_edges(START, self.first)
        graph.add_conditional_edges("scope", self.after_paid("approve_scope"))
        graph.add_conditional_edges("approve_scope", self.after_approval("find"))
        graph.add_conditional_edges("find", self.after_paid("approve_sources"))
        graph.add_conditional_edges("approve_sources", self.after_sources)
        graph.add_conditional_edges("search", self.after_paid("approve_sources"))
        graph.add_conditional_edges("write", self.after_write)
        graph.add_conditional_edges("decide", self.after_decision)
        graph.add_conditional_edges("audit", self.after_audit)
        graph.add_conditional_edges("review", self.after_paid("audit"))
        graph.add_conditional_edges("checked", self.after_paid("approve_publishing"))
        graph.add_conditional_edges("approve_publishing", self.after_publishing)
        graph.add_conditional_edges("gather", self.after_paid("revise"))
        graph.add_conditional_edges("revise", self.after_paid("audit"))
        graph.add_edge("publish", END)
        graph.add_conditional_edges("budget", self.after_budget)
        return graph

    # Stages (plain work, no pause)

    def scope(self, run: DocumentRun) -> Update:
        blocked = self.over(run, self.policy(run).estimates.scope, "scope")
        if blocked is not None:
            return blocked
        questions = self.apart(self._stages.sources.scope, run, self.policy(run))
        return {
            "stage": Stage.SCOPE,
            "blocked": None,
            "questions": questions,
            "notes": (*run.notes, f"questions planned: {len(questions)}"),
        }

    def find(self, run: DocumentRun) -> Update:
        blocked = self.over(run, self.policy(run).estimates.find, "find")
        if blocked is not None:
            return blocked
        listing = self.apart(self._stages.sources.find, run, self.policy(run))
        return {
            "stage": Stage.SOURCES,
            "blocked": None,
            "notes": (*run.notes, "sources found"),
            "listing": listing,
        }

    def search(self, run: DocumentRun) -> Update:
        """What was asked for at the sources pause, searched, before the pause asks again."""
        blocked = self.over(run, self.policy(run).estimates.find, "search")
        if blocked is not None:
            return blocked
        who = "you" if run.answer is None or run.answer.by is None else "the stand-in"
        listing = self.apart(self._stages.sources.more, run, self.policy(run), run.asked, who)
        return {
            "blocked": None,
            "asked": (),
            "searches": run.searches + 1,
            "notes": (*run.notes, f"searched for {len(run.asked)} more"),
            "listing": listing,
        }

    def write(self, run: DocumentRun) -> Update:
        words = run.request.words or self.policy(run).words
        blocked = self.over(run, self.policy(run).estimates.write(words), "write")
        if blocked is not None:
            return blocked
        written = self.apart(self._stages.writing.write, run, self.policy(run), self.left(run))
        if written.held is not None:
            return self.cut_short(run, "write", written.held)
        if written.document is None:
            raise RuntimeError("the writing left no sections; nothing to check or publish")
        note = f"written: {written.sections} sections" + (
            f", {len(written.failed)} failed" if written.failed else ""
        )
        return {
            "stage": Stage.WRITING,
            "blocked": None,
            "document": written.document,
            "sections": written.sections,
            "failed": written.failed,
            "notes": (*run.notes, note),
        }

    def audit(self, run: DocumentRun) -> Update:
        # after a round of changes both sides of them are ruled on, the new statements and the replaced ones
        sides = 2 if run.revisions else 1
        blocked = self.over(run, sides * self.policy(run).estimates.audit, "audit")
        if blocked is not None:
            return blocked
        result = self.apart(self._stages.checking.audit, run, self.policy(run))
        if result.total == 0 and result.moved is None:
            raise RuntimeError("the audit found no cited statements; a review would have nothing to go on")
        return {
            "stage": Stage.CHECKING,
            "blocked": None,
            "audits": (*run.audits, result),
            "notes": (*run.notes, f"audit: {result.render()}"),
        }

    def review(self, run: DocumentRun) -> Update:
        need = self.policy(run).review_rounds * self.policy(run).estimates.review(run.sections)
        blocked = self.over(run, need, "review")
        if blocked is not None:
            return blocked
        written = self.apart(self._stages.checking.review, run, self.policy(run), self.left(run))
        if written.held is not None:
            return self.cut_short(run, "review", written.held)
        if written.document is None:
            raise RuntimeError("the review left no sections; nothing to check or publish")
        note = f"review {run.reviews + 1} done" + (
            f"; {len(written.failed)} fixes left unfinished" if written.failed else ""
        )
        return {
            "blocked": None,
            "document": written.document,
            "reviews": run.reviews + 1,
            "notes": (*run.notes, note),
        }

    def gather(self, run: DocumentRun) -> Update:
        """What the changes need that no source holds, searched for before the writers make them."""
        revision = run.revision
        if revision is None:
            raise RuntimeError("nothing to gather for: the run has no changes waiting")
        blocked = self.over(run, self.policy(run).estimates.gather, "gather")
        if blocked is not None:
            return blocked
        who = "you" if run.answer is None or run.answer.by is None else "the stand-in"
        supplied = self.apart(self._stages.sources.gather, run, self.policy(run), revision, who)
        vain = tuple(dict.fromkeys(m.lacks for m in supplied.material if not m.files))
        notes = [
            f"{m.section} lacked: {m.lacks} "
            + (f"Sources added: {', '.join(m.files)}" if m.files else "Searched; no source found")
            for m in supplied.material
        ]
        return {
            "blocked": None,
            "revision": supplied,
            "sought": (*run.sought, *vain),
            "notes": (*run.notes, *notes),
        }

    def revise(self, run: DocumentRun) -> Update:
        """The changes the user asked for at the publishing pause, made by the section writers in one round;
        then audited again, looked at by the red team again, and back to the user."""
        revision = run.revision
        if revision is None:
            raise RuntimeError("nothing to revise: the run has no changes waiting")
        blocked = self.over(run, self.policy(run).estimates.review(run.sections), "revise")
        if blocked is not None:
            return blocked
        written = self.apart(self._stages.checking.revise, run, self.policy(run), self.left(run), revision)
        if written.held is not None:
            return self.cut_short(run, "revise", written.held)
        if written.document is None:
            raise RuntimeError("the revision left no sections; nothing to check or publish")
        notes = [
            f"your changes made: {len(revision.instructions)} instructions, {len(revision.findings)} findings"
            + (f"; {len(written.failed)} revisions left unfinished" if written.failed else "")
        ]
        notes += [f"not made, no section holds it: {u}" for u in written.unplaced]
        return {
            "stage": Stage.CHECKING,
            "blocked": None,
            "document": written.document,
            "revision": None,
            "revisions": run.revisions + 1,
            "notes": (*run.notes, *notes),
        }

    @staticmethod
    def cut_short(run: DocumentRun, step: Literal["write", "review", "revise"], held: str) -> Update:
        """A step a limit refused partway: the run waits at the budget question, to be retried once the
        limit allows (a machine-wide limit resets at midnight UTC), not carried on as if it were done."""
        return {
            "blocked": step,
            "need": 0.0,
            "held": held,
            "notes": (*run.notes, f"{step} stopped short: {held}"),
        }

    def checked(self, run: DocumentRun) -> Update:
        """Written and checked: the red team looks at the finished document, and the run waits to be published
        (its stage says so while it waits). A red team that fails doesn't stop the run: its findings are
        advice for the user, not a gate."""
        blocked = self.over(run, self.policy(run).estimates.attack, "checked")
        if blocked is not None:
            return blocked
        try:
            report = self.apart(self._stages.checking.attack, run, self.policy(run))
        except WorkerError as error:
            return {
                "stage": Stage.PUBLISHING,
                "blocked": None,
                "flaws": (),
                "notes": (*run.notes, f"the red team failed: {str(error)[:200]}"),
            }
        return {
            "stage": Stage.PUBLISHING,
            "blocked": None,
            "flaws": report.shown,
            "notes": (
                *run.notes,
                f"red team: {len(report.shown)} flaws shown, {len(report.unshown)} dropped"
                + (f", {len(report.refuted)} refuted by the cited source" if report.refuted else ""),
            ),
        }

    def publish(self, run: DocumentRun) -> Update:
        titled = (f"title set by you: {run.title}",) if run.title is not None else ()
        page = self.apart(self._stages.publishing.publish, run, self.policy(run))
        return {
            "stage": Stage.PUBLISHED,
            "page": page,
            "notes": (*run.notes, *titled, f"page written: {page}"),
        }

    @staticmethod
    def apart[**P, T](work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Runs a stage in a fresh thread, outside the graph's context: LangGraph hands its configuration to
        whatever runs inside a node through context variables, and a model call (a LangChain agent, itself a
        LangGraph graph) then took the pipeline's checkpointer as its own and failed (2026-11-01, the first
        real run: "SqliteSaver does not support async methods"). A new thread starts with no context."""
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(work, *args, **kwargs).result()

    # Pauses for the user

    def approve_scope(self, run: DocumentRun) -> Update:
        """The first pause: what the document will answer, in plain questions, before anything is searched. A
        misread topic is cheapest to catch here (moe-systems, 2026-11-22: noticed only in the document)."""
        listed = "\n".join(f"{n}. {q}" for n, q in enumerate(run.questions, 1))
        answer = self.ask(
            Question(
                title=self.SCOPE_QUESTION,
                details=f"The document will answer these questions, for {run.request.reader}:\n\n{listed}\n\n"
                "Untick any to leave out, add your own, then approve; if they miss what you meant, stop and "
                "start again in other words.",
                choices=(Choice.YES, Choice.STOP),
                items=run.questions,
                criteria=(
                    "Each question is about the topic as asked, at the reader's level.",
                    "Together they cover what the topic asks for; nothing it names is missing.",
                    "No two questions ask the same thing; untick one of a pair that does.",
                    "Add a question only for something the topic names and no question covers.",
                ),
                delegable=True,
            )
        )
        update = self.answered(run, answer)
        if answer.choice is Choice.YES and (answer.drop or answer.add):
            kept = tuple(q for n, q in enumerate(run.questions, 1) if n not in answer.drop)
            added = tuple(" ".join(q.split()) for q in answer.add if q.strip())
            update["questions"] = (*kept, *added)
            notes = [f"questions left out: {len(run.questions) - len(kept)}"] if answer.drop else []
            notes += [f"your questions added: {len(added)}"] if added else []
            update["notes"] = (*update["notes"], *notes)
        return update

    def approve_sources(self, run: DocumentRun) -> Update:
        spent = self._stages.spending.spent(run)
        words = run.request.words or self.policy(run).words
        rest = (
            self.policy(run).expected(words)
            - self.policy(run).estimates.scope
            - self.policy(run).estimates.find
        )
        answer = self.ask(
            Question(
                title=self.SOURCES_QUESTION,
                details=f"{run.listing}\nAdd or remove sources below, or search for more, then approve. "
                f"Spent so far ${spent:.2f} of ${run.request.budget:.2f}; the rest is expected to cost "
                f"about ${rest:.2f}.",
                choices=(Choice.YES, Choice.SEARCH, Choice.STOP),
                searches=True,
                criteria=(
                    "Open a few sources before deciding, above all those meant for the threads that matter "
                    "most, and check that each is what its title says, on the topic, and readable.",
                    "For a thread no source covers that a source could (facts, figures, results, how "
                    "something works), choose search, with a few keywords narrower than the topic or the "
                    "exact title of a work that answers it, if you are sure it exists; prefer the primary "
                    "source (the paper, the organization's own report or documentation) to a report on it.",
                    "Don't search for a thread the writers compose from the sources themselves (a worked "
                    "example, a comparison, conclusions), nor again for one a search asked for at this pause "
                    "didn't find: the writers say what no source covers. The finder's own rounds, before "
                    "this pause, don't count: they stop early and can be asked in better words.",
                    "A thread can ask for several things: compare each thing it and the brief name with the "
                    "sources. One that no source covers is a gap to search for, even when a source covers "
                    "the rest of its thread; a superseded draft where a final version exists is one too.",
                    "A covered thread marked as weak evidence is worth one search at this pause when a "
                    "stronger work exists: the full study behind an abstract or a summary, a later one, the "
                    "primary source. Judge it by its evidence, not by its being covered.",
                    "Approve when the sources are on the topic and trustworthy enough for the reader.",
                    "Stop only when the sources are mostly off the topic or unusable (another language, "
                    "pages without content), so writing from them would waste the budget.",
                ),
                evidence=(run.sources.relative_to(run.folder).as_posix(),),
                delegable=True,
            )
        )
        update = self.answered(run, answer)
        if answer.choice is Choice.SEARCH:
            update["asked"] = tuple(" ".join(a.split()) for a in answer.add if a.strip())
        return update

    def decide(self, run: DocumentRun) -> Update:
        answer = self.ask(
            Question(
                title="Some sections failed their checks",
                details="\n".join(run.failed)
                + "\nretry: try them again; accept: take them as they are; drop: leave them out.",
                choices=(Choice.RETRY, Choice.ACCEPT, Choice.DROP, Choice.STOP),
                criteria=(
                    "Accept when what failed is small next to the whole (a length a few percent over its "
                    "limit, a minor format rule) and the content is there: the writers have tried already.",
                    "Retry when the failure is one another attempt can plausibly fix and is not small.",
                    "Drop only what the document can do without.",
                ),
                evidence=self.written(run),
                delegable=True,
            )
        )
        if answer.choice in (Choice.RETRY, Choice.ACCEPT, Choice.DROP):
            self.apart(self._stages.writing.settle, run, answer.choice)
        return self.answered(run, answer)

    def approve_publishing(self, run: DocumentRun) -> Update:
        audit = run.audits[-1].render() if run.audits else "not audited"
        trend = self.trend(run)
        spent = self._stages.spending.spent(run)
        issues = (
            ReferenceCheck.issues(run.document.read_text())
            if run.document is not None and run.document.is_file()
            else ()
        )
        flagged = "".join(f"\n- {i}" for i in issues)
        references = f"References to check ({len(issues)}):{flagged}\n" if issues else ""
        fixable = self.fixable(run)
        others = [f for f in run.flaws if f not in fixable]
        found = "".join(f"\n{n}. {item}" for n, item in enumerate(self.items(fixable), 1))
        listed = (
            f"Findings to fix unless you untick them, the red team's and then the citation audit's "
            f"({len(fixable)}):{found}\n"
            if fixable
            else ""
        )
        remarks = "".join(f"\n- [{f.kind}] {f.where}: {f.flaw}" for f in others)
        vain = "".join(f"\n- {s}" for s in run.sought)
        sought = f"Searched for, and no source found:{vain}\n" if run.sought else ""
        noted = (
            f"The red team's other remarks, not for the writers ({len(others)}):{remarks}\n" if others else ""
        )
        answer = self.ask(
            Question(
                title=self.PUBLISHING_QUESTION,
                details=f"The document: {run.document}\nCitations: {audit}; fact reviews: {run.reviews}; "
                f"your rounds of changes: {run.revisions}.\n{trend}{listed}{noted}{sought}{references}"
                f"Cost: ${spent:.2f} of ${run.request.budget:.2f}.\n"
                "yes writes the page beside the run. revise has the writers make the ticked findings and "
                "your own instructions in one round (about "
                f"${self.policy(run).estimates.review(run.sections):.2f}), audits again and comes back here. "
                "An instruction quoting a passage in double quotes, or naming a section's title, is about "
                "that place; one naming neither is a rule for the whole document. What a change needs and "
                "no source holds is searched for first, and the section it belongs in rewritten from it."
                + (
                    f" earlier publishes the version with the best audit ({self.best_share(run):.0%}) as it "
                    "was at its pause, from the run's history."
                    if self.worse(run)
                    else ""
                ),
                choices=(
                    Choice.YES,
                    Choice.REVISE,
                    *((Choice.EARLIER,) if self.worse(run) else ()),
                    Choice.STOP,
                ),
                items=self.items(fixable),
                instructions=True,
                criteria=(
                    "Check every finding against the document and its sources before keeping it: untick one "
                    "the document or a source shows to be wrong, and recompute any number it is about.",
                    "Untick only on what you read in this run's files, and name the file in your checks; "
                    "never from memory of a paper or of the field.",
                    "When the details say the last round lowered the support, it made the document worse: "
                    "don't publish it as it is; revise, telling the writers to remove or source what that "
                    "round added without support, or, when revise isn't offered, choose earlier.",
                    "Keep a finding that something the brief asks for is missing or too thin, also when no "
                    "source here covers it: it is searched for, and the section rewritten from what is "
                    "found. You may ask for such an addition yourself, naming the section. Untick it only "
                    "when the details list it as searched for with no source found: the writers may only "
                    "write what the sources say, and saying so is right.",
                    "Choose revise when a real flaw stays ticked or you add an instruction for one; yes when "
                    "none is left. Remarks not for the writers, and references to check, are no reason to "
                    "revise: the writers can't fix them.",
                ),
                evidence=self.written(run),
                delegable=True,
            )
        )
        update = self.answered(run, answer)
        if answer.choice is Choice.YES and answer.title is not None and answer.title != run.heading:
            update["title"] = answer.title
        if answer.choice is Choice.YES and answer.by is not None:
            left = [i for n, i in enumerate(self.items(fixable), 1) if n not in answer.drop]
            update["notes"] = (*update["notes"], *(f"published with this left to fix: {i}" for i in left))
        if answer.choice is Choice.REVISE:
            update["revision"] = Revision(
                findings=tuple(f for n, f in enumerate(fixable, 1) if n not in answer.drop),
                instructions=tuple(" ".join(i.split()) for i in answer.add if i.strip()),
            )
            update["stage"] = Stage.CHECKING
        return update

    @staticmethod
    def fixable(run: DocumentRun) -> tuple[Finding, ...]:
        """What the writers can fix: the red team's findings about the text, not about how documents are made,
        and the statements the last audit ruled short of full support."""
        lacking = run.audits[-1].lacking if run.audits else ()
        return (*(f for f in run.flaws if f.kind is FlawKind.REVISE), *lacking)

    @staticmethod
    def items(findings: tuple[Finding, ...]) -> tuple[str, ...]:
        return tuple(f'{f.where}: {f.flaw} ("{f.evidence[:160]}")' for f in findings)

    def budget(self, run: DocumentRun) -> Update:
        spent = self._stages.spending.spent(run)
        if run.held is not None:
            question = Question(
                title="A spending limit stopped the run",
                details=f"Spent ${spent:.2f} of ${run.request.budget:.2f}. The {run.blocked} step stopped "
                f"short: {run.held}. Retry it once the limit allows (a machine-wide limit resets at "
                "midnight UTC), raise the run's budget if that is the limit, or stop.",
                choices=(Choice.RETRY, Choice.BUDGET, Choice.STOP),
            )
        else:
            question = Question(
                title="The budget would run out",
                details=f"Spent ${spent:.2f} of ${run.request.budget:.2f}; the next step ({run.blocked}) is "
                f"expected to cost about ${run.need:.2f}. Raise the budget to go on, or stop.",
                choices=(Choice.BUDGET, Choice.STOP),
            )
        answer = self.ask(question)
        update = self.answered(run, answer)
        update["held"] = None
        if answer.choice is Choice.BUDGET and answer.budget is not None:
            update["request"] = run.request.model_copy(update={"budget": answer.budget})
        return update

    @classmethod
    def trend(cls, run: DocumentRun) -> str:
        """The citation support audit by audit, so a round of changes that lowered it is seen at the
        publishing (2026-12-18: the data run's second round fell from 90% to 70% and was published)."""
        if len(run.audits) < 2:
            return ""
        shares = " → ".join(f"{a.share:.0%}" for a in run.audits)
        line = f"Citations fully supported, audit by audit: {shares}"
        if cls.worse(run):
            line += (
                f". The latest is below an earlier {cls.best_share(run):.0%}: the last round "
                "lowered the support (the earlier versions are kept in the run's history)"
            )
        return line + ".\n"

    MARGIN: ClassVar[float] = 0.02  # a drop in support that counts: about three statements of 150

    @staticmethod
    def shown(run: DocumentRun) -> tuple[AuditResult, ...]:
        """The audits of the versions that reached the publishing pause: the first audit, before the
        review, never did when there was a review."""
        return run.audits[1:] if run.reviews else run.audits

    @classmethod
    def best_share(cls, run: DocumentRun) -> float:
        earlier = cls.shown(run)[:-1]
        return max((a.share for a in earlier), default=0.0)

    @classmethod
    def worse(cls, run: DocumentRun) -> bool:
        """Whether an earlier version at this pause had better support than the one here now: then it can be
        published instead (2026-12-21: the production run's rounds fell 85% → 80% → 75%, revise was no
        longer offered, and the stand-in could only stop the run, the 85% version unused). Only an audit of
        the changes can say so, and by more than a statement or two or the sampling of a big change: two
        whole audits differ by the referee's and the sample's chance alone (the same day, the guardrails
        run: its rounds' fixes thrown away)."""
        shown = cls.shown(run)
        if len(shown) < 2 or shown[-1].moved is None:
            return False
        return cls.best_share(run) - shown[-1].share > max(cls.MARGIN, 2 * shown[-1].error)

    @staticmethod
    def written(run: DocumentRun) -> tuple[str, ...]:
        """The document and its sources, relative to the run's folder: the evidence of the later pauses."""
        files = [run.document] if run.document is not None and run.document.is_file() else []
        files += [run.sources] if run.sources.is_dir() else []
        return tuple(f.relative_to(run.folder).as_posix() for f in files if f.is_relative_to(run.folder))

    def ask(self, question: Question) -> Answer:
        return Answer.model_validate(interrupt(question.model_dump(mode="json")))

    def answered(self, run: DocumentRun, answer: Answer) -> Update:
        who = "you" if answer.by is None else "the stand-in"
        update: Update = {"answer": answer, "notes": (*run.notes, f"{who} answered {answer.choice}")}
        if answer.choice is Choice.STOP:
            update["stage"] = Stage.STOPPED
        return update

    # Routing

    @staticmethod
    def first(run: DocumentRun) -> str:
        """A tutorial from a repository starts at its sources: questions planned from the topic alone, before
        the code is read, would ask the writers for features the code may not have (repo-tutorial step 5)."""
        return "scope" if run.request.repository is None else "find"

    def after_paid(self, then: str) -> Any:
        def route(run: DocumentRun) -> str:
            return "budget" if run.blocked else then

        return route

    def after_approval(self, then: str) -> Any:
        def route(run: DocumentRun) -> str:
            return END if run.stage is Stage.STOPPED else then

        return route

    def after_sources(self, run: DocumentRun) -> str:
        if run.stage is Stage.STOPPED:
            return END
        return "search" if run.asked else "write"

    def after_write(self, run: DocumentRun) -> str:
        if run.blocked:
            return "budget"
        return "decide" if run.failed else "audit"

    def after_publishing(self, run: DocumentRun) -> str:
        if run.stage is Stage.STOPPED:
            return END
        return "gather" if run.revision is not None else "publish"

    def after_decision(self, run: DocumentRun) -> str:
        if run.stage is Stage.STOPPED:
            return END
        return "write"  # retried sections run again; accepted or dropped ones let the project finish

    def after_audit(self, run: DocumentRun) -> str:
        if run.blocked:
            return "budget"
        # Every document is reviewed once, whatever its citations score: the reader review finds what no
        # citation check can, and a document with well-supported citations skipped all review before
        # (2026-11-13, docs/design/self-correction.md). Claims are checked too when the audit falls short.
        if self.policy(run).review_rounds and not run.reviews:
            return "review"
        return "checked"

    def after_budget(self, run: DocumentRun) -> str:
        if run.stage is Stage.STOPPED or run.blocked is None:
            return END
        return run.blocked

    # Budget

    def left(self, run: DocumentRun) -> float:
        return max(run.request.budget - self._stages.spending.spent(run), 0.0)

    def over(
        self,
        run: DocumentRun,
        need: float,
        step: Literal["scope", "find", "search", "write", "audit", "review", "checked", "gather", "revise"],
    ) -> Update | None:
        if self.left(run) >= need:
            return None
        return {"blocked": step, "need": need, "notes": (*run.notes, f"paused before {step}: budget")}

    # The user's commands

    def config(self, name: str) -> Any:
        return {"configurable": {"thread_id": name}}

    def start(self, request: RunRequest, folder: Path) -> DocumentRun:
        if self.exists(request.name):
            raise ValueError(f"a run named {request.name!r} exists already: `agentswarm runs`")
        try:
            with Working(folder):
                self._graph.invoke(DocumentRun(request=request, folder=folder), self.config(request.name))
        finally:
            self.keep(request.name)
        self.settle(request.name)
        return self.run(request.name)

    # The stand-in in the user's seat (control/stand_in.py, docs/design/outer-loop.md)

    STAND_IN_ROUNDS: ClassVar[int] = 2  # rounds of changes it may ask for; then it must finish or stop
    # and while the last audit names statements short of support, which the writers can fix: the production
    # run stopped after two rounds with three such statements named and no way to have them fixed (2026-12-21)
    STAND_IN_ROUNDS_NAMED: ClassVar[int] = 4
    # the support below which finishing is the user's decision: with four rounds allowed and minor flaws no
    # longer a stop, it published the regulation run at 66%, where the chapters before it ended at 80-85%
    # (2026-12-22)
    STAND_IN_SUPPORT: ClassVar[float] = 0.75
    LAST_ROUND: ClassVar[str] = (
        "No round of changes is left, and this replaces what is said above about revising. Choose yes when "
        "every real flaw still in the document is minor: name each in your reasons, and untick only the "
        "findings that are wrong; those left ticked are listed for the owner. A statement that is false, "
        "that its source contradicts, or that would mislead the reader is not minor: then choose earlier if "
        "it is offered and that version doesn't have the flaw, or stop."
    )
    STAND_IN_SEARCHES: ClassVar[int] = 2  # rounds of searches it may ask for at the sources
    STAND_IN_ANSWERS: ClassVar[int] = 12  # answers in a row, against a loop
    MEANINGS: ClassVar[dict[Choice, str]] = {
        Choice.YES: "approve, and the run goes on",
        Choice.STOP: "end the run here, without a finished document",
        Choice.RETRY: "try the failed parts again (it costs another attempt)",
        Choice.ACCEPT: "take the failed parts as they are and go on",
        Choice.DROP: "leave the failed parts out and go on",
        Choice.SEARCH: "search for what the added lines name, add the sources that fit, and ask again",
        Choice.EARLIER: "publish the earlier version with the best audit, as it was at its pause; the run "
        "ends there and its page is written",
        Choice.REVISE: "one more round: the writers make the ticked findings and the added instructions, "
        "with new sources searched for where they need them, then "
        "the document is audited and checked again and comes back to this question",
    }

    def settle(self, name: str) -> None:
        """The stand-in answers the pauses it may, one after another, while the run was started with it; a
        pause it may not answer, or one it can't, waits for the user, the reason shown on the run's page."""
        stand_in = self._stages.stand_in
        for _ in range(self.STAND_IN_ANSWERS):
            question = self.waiting(name) if self.exists(name) else None
            if stand_in is None or question is None or not question.delegable:
                return
            run = self.run(name)
            if not run.request.stand_in:
                return
            pause = self.pause(run, question)
            low = question.title == self.PUBLISHING_QUESTION and self.low(run)
            if low and Choice.REVISE.value not in [c.name for c in pause.choices]:
                raise StandInLeft(f"{low}, and it has no round of changes left")  # no need to ask it
            try:
                try:
                    answer = self.replied(name, stand_in, run, pause)
                except (
                    ValueError
                ) as refused:  # told why, and asked once more: a search without its words left
                    # a run waiting overnight for a line the stand-in could have written (2026-12-22)
                    told = f"{pause.details}\n\nYour last answer here was refused: {refused}. Answer again."
                    answer = self.replied(name, stand_in, run, pause.model_copy(update={"details": told}))
            except (ValueError, WorkerError) as error:
                raise StandInLeft(f"the stand-in left “{question.title}” to you: {error}") from error
            if low and answer.choice is not Choice.REVISE:
                raise StandInLeft(f"{low}. It would have answered {answer.choice}: {answer.reasons}")
            self.answer(name, answer)

    def replied(self, name: str, stand_in: StandIns, run: DocumentRun, pause: Pause) -> Answer:
        """The stand-in's answer; raises ValueError, saying why, when the run can't take it."""
        reply = stand_in.answer(run, pause)
        answer = Answer(
            choice=Choice(reply.choice),
            drop=reply.untick,
            add=reply.text,
            by=stand_in.model,
            checks=reply.checks,
            reasons=reply.reasons,
        )
        self.check(name, answer)
        return answer

    @classmethod
    def low(cls, run: DocumentRun) -> str | None:
        """Why finishing this document is the user's decision, when its citations' support is that low."""
        if not run.audits or run.audits[-1].share >= cls.STAND_IN_SUPPORT:
            return None
        return (
            f"the stand-in left “{cls.PUBLISHING_QUESTION}” to you: {run.audits[-1].share:.0%} of the cited "
            f"statements are fully supported, below the {cls.STAND_IN_SUPPORT:.0%} it may finish at"
        )

    def pause(self, run: DocumentRun, question: Question) -> Pause:
        """The question as the stand-in is given it: rounds of changes stop being offered after a few."""
        publishing = question.title == self.PUBLISHING_QUESTION
        named = bool(run.audits and run.audits[-1].lacking)
        rounds = self.STAND_IN_ROUNDS_NAMED if named else self.STAND_IN_ROUNDS
        spent = run.revisions >= rounds
        offered = [
            c
            for c in question.choices
            if not (c is Choice.REVISE and spent)
            and not (c is Choice.SEARCH and run.searches >= self.STAND_IN_SEARCHES)
        ]
        text = (
            "instructions for the writers, one change a line: quote a passage in double quotes or name a "
            "section's title to place it. Double quotes hold only words copied from the document as they "
            "stand there; wording you suggest goes without them"
            if question.instructions
            else "with search, at least one line: each a search, a few keywords or a work's exact title"
            if question.searches and Choice.SEARCH in offered
            else "questions of your own, one a line"
            if question.items
            else None
        )
        return Pause(
            title=question.title,
            details=self.current(run, question.details),
            choices=tuple(
                PauseChoice(
                    name=c.value,
                    meaning="the document is finished: the run ends here and its page is written"
                    if publishing and c is Choice.YES
                    else self.MEANINGS[c],
                )
                for c in offered
            ),
            items=question.items,
            text=text,
            criteria=(*question.criteria, self.LAST_ROUND) if publishing and spent else question.criteria,
            evidence=question.evidence,
            delegable=question.delegable,
        )

    def check(self, name: str, answer: Answer) -> None:
        """Raises ValueError, saying why, when the run can't take this answer now; needs no model, so the
        studio answers at once before handing the step to the background."""
        if not self.exists(name):
            raise ValueError(f"no run named {name!r}")
        if self.running(name):
            raise ValueError(f"{name} is running a step now: answer it once that step ends")
        question = self.waiting(name)
        if question is None:
            if self.failed(name) is not None and answer.choice is Choice.RETRY:
                return
            raise ValueError(f"{name} isn't waiting for an answer")
        if answer.choice not in question.choices:
            raise ValueError(f"{name} can't take {answer.choice} now: {', '.join(question.choices)}")
        if answer.choice is Choice.BUDGET and answer.budget is None:
            raise ValueError("raising the budget needs the new total")
        if answer.title is not None:
            if not (question.instructions and answer.choice is Choice.YES):
                raise ValueError("a title is given only when publishing")
            if not answer.title.strip() or "\n" in answer.title:
                raise ValueError("the title is one line of text")
        if question.instructions:
            self.instructed(name, question, answer)
        elif question.searches:
            if answer.choice is Choice.SEARCH and not any(a.strip() for a in answer.add):
                raise ValueError(
                    "say what to search for: a few keywords, or a work's exact title, one a line"
                )
            if answer.choice is not Choice.SEARCH and any(a.strip() for a in answer.add):
                raise ValueError("searches go with search; approve takes the sources as they are")
        elif answer.add and not question.items:
            raise ValueError(f"{name} isn't asking for questions now")
        # at the publishing, unticked findings matter only to revise (the studio sends them with any choice)
        ignored = question.instructions and answer.choice is not Choice.REVISE
        if answer.drop and not ignored:
            if not question.items:
                raise ValueError(f"{name} has nothing to leave out now")
            wrong = [n for n in answer.drop if not 1 <= n <= len(question.items)]
            item = "finding" if question.instructions else "question"
            if wrong:
                raise ValueError(f"no {item} numbered {wrong[0]}: they run from 1 to {len(question.items)}")
            if (
                answer.choice is Choice.YES
                and not question.instructions
                and len(set(answer.drop)) == len(question.items)
                and not answer.add
            ):
                raise ValueError("leaving out every question leaves nothing to write: stop the run instead")
        run = self.run(name)
        sourcing = question.title == self.SOURCES_QUESTION
        if sourcing and answer.choice is Choice.YES and not DocumentImport.files([run.sources]):
            raise ValueError(f"no documents in {run.sources} yet: add at least one, then approve")

    def instructed(self, name: str, question: Question, answer: Answer) -> None:
        """The publishing pause's answer: instructions go with revise, and a passage one quotes must be in the
        document word for word, or the writers couldn't find it either."""
        if answer.choice is Choice.YES and answer.add:
            raise ValueError("your instructions go with revise; yes publishes the document as it is")
        if answer.choice is not Choice.REVISE:
            return
        kept = len(question.items) - len(set(answer.drop) & set(range(1, len(question.items) + 1)))
        if not kept and not any(i.strip() for i in answer.add):
            raise ValueError("nothing to revise: keep a finding ticked or write an instruction")
        document = self.run(name).document
        text = document.read_text() if document is not None and document.is_file() else ""
        for instruction in answer.add:
            missing = UserRevisions.missing(instruction, text)
            if missing is not None:
                raise ValueError(
                    f'the passage "{missing[:80]}" isn\'t in the document word for word: copy it from the '
                    "document, or leave the passage out to place the change by its section, or anywhere"
                )

    def answer(self, name: str, answer: Answer) -> DocumentRun:
        self.check(name, answer)
        if answer.choice is Choice.EARLIER:
            return self.publish_earlier(name, answer)
        try:
            with Working(self.run(name).folder):
                if self.waiting(name) is None:  # a retry of the step that failed
                    self._graph.invoke(None, self.config(name))
                else:
                    self._graph.invoke(Command(resume=answer.model_dump(mode="json")), self.config(name))
        finally:
            self.keep(name)
        if answer.by is None:
            self.settle(name)
        return self.run(name)

    def publish_earlier(self, name: str, answer: Answer) -> DocumentRun:
        """The best earlier version published: the run goes back to that version's publishing pause, as the
        history's continue does, and yes is answered there, by whoever chose earlier, with their reasons."""
        best = self.best_publishing(name)
        self.continue_from(name, best.id)
        reasons = f"published the earlier version ({best.facts}). {answer.reasons or ''}".strip()
        return self.answer(
            name, answer.model_copy(update={"choice": Choice.YES, "drop": (), "add": (), "reasons": reasons})
        )

    def best_publishing(self, name: str) -> Moment:
        """The publishing pause before this one, on the way here, whose version had the best audit; the
        earliest of equals."""
        path = self.timeline(name).path
        earlier = [
            m
            for m in path[:-1]
            if m.pause and m.kept and m.title == self.PUBLISHING_QUESTION and m.run.audits
        ]
        if not earlier:
            raise ValueError("no earlier version reached the publishing: revise, publish or stop")
        best = max(earlier, key=lambda m: m.run.audits[-1].share)
        if not self.worse(path[-1].run):
            raise ValueError("no earlier version has better support than this one")
        return best

    # The sources at their pause: removed and put back in the studio, never by hand in the folder (the user,
    # 2026-11-25: "All interactions should be on the studio. I don't want any side-effects by magic")

    REMOVED: ClassVar[str] = "removed-sources"  # beside sources/, where a removed file waits to be put back

    def sourcing(self, name: str, file: str, folder: Path) -> Path:
        """The file, when the run waits at its sources and the name is one of the folder's documents."""
        if self.running(name):
            raise ValueError(f"{name} is running a step now")
        question = self.waiting(name)
        if question is None or question.title != self.SOURCES_QUESTION:
            raise ValueError("sources can be removed or put back only while the run waits for its sources")
        path = folder / file
        if file != Path(file).name or file.startswith(".") or not path.is_file():
            raise ValueError(f"no file {file!r} there")
        if file in (ReadingFolder.LISTING, ReadingFolder.RECORDS):
            raise ValueError(f"{file} is the reading list, not a source")
        return path

    def remove_source(self, name: str, file: str) -> None:
        run = self.run(name)
        path = self.sourcing(name, file, run.sources)
        aside = run.folder / self.REMOVED
        aside.mkdir(exist_ok=True)
        path.replace(aside / file)
        listed = ReadingFolder.load(run.sources)
        if listed is not None:
            listed.marked(file, removed=True).save(run.sources)

    def restore_source(self, name: str, file: str) -> None:
        run = self.run(name)
        path = self.sourcing(name, file, run.folder / self.REMOVED)
        path.replace(run.sources / file)
        listed = ReadingFolder.load(run.sources)
        if listed is not None:
            listed.marked(file, removed=False).save(run.sources)

    def source_titles(self, name: str) -> dict[str, str]:
        """Each file's title from the reading list, shown beside its name: an arXiv number says nothing."""
        listed = ReadingFolder.load(self.run(name).sources)
        if listed is None:
            return {}
        return {f.file or f.removed or "": f.paper.title for f in listed.papers if f.file or f.removed}

    def removed_sources(self, name: str) -> list[str]:
        aside = self.run(name).folder / self.REMOVED
        return sorted(p.name for p in aside.iterdir() if p.is_file()) if aside.is_dir() else []

    # The history: every pause reached, read and continued from (history.py)

    def keep(self, name: str) -> None:
        """The run's files saved under the moment it stopped at: a pause, or its end."""
        if not self.exists(name):
            return
        snapshot = self._graph.get_state(self.config(name))
        if self.waiting(name) is not None or not snapshot.next:
            RunFiles(self.run(name).folder).save(self.checkpoint(snapshot.config))

    @staticmethod
    def checkpoint(config: Any) -> str:
        """A checkpoint's id, from the configuration LangGraph names it by."""
        return str(config["configurable"]["checkpoint_id"])

    def history(self, name: str) -> tuple[Moment, ...]:
        """Every moment of every version, oldest first."""
        return self.chronicle(name).moments()

    def timeline(self, name: str) -> Timeline:
        """The history as the user is shown it: the way here, and the other versions."""
        return self.chronicle(name).timeline()

    def chronicle(self, name: str) -> History:
        run = self.run(name)
        head = self.checkpoint(self._graph.get_state(self.config(name)).config)
        checkpoints = [
            Checkpoint(
                id=self.checkpoint(s.config),
                parent=self.checkpoint(s.parent_config) if s.parent_config else None,
                when=datetime.fromisoformat(s.created_at or "1970-01-01T00:00:00+00:00"),
                run=DocumentRun.model_validate(s.values) if s.values else None,
                question=next(
                    (Question.model_validate(i.value) for t in s.tasks for i in t.interrupts), None
                ),
                end=not s.next,
            )
            for s in self._graph.get_state_history(self.config(name))
        ]
        return History(checkpoints, head, RunFiles(run.folder))

    def moment(self, name: str, moment: str) -> Moment:
        for m in self.history(name):
            if m.id == moment:
                return m
        raise ValueError(f"{name} has no moment {moment}")

    def check_continue(self, name: str, moment: str) -> Moment:
        """Raises ValueError, saying why, when the run can't continue from that moment now."""
        if self.running(name):
            raise ValueError(f"{name} is running a step now: continue from another moment once it ends")
        chosen = self.moment(name, moment)
        if not chosen.pause:
            raise ValueError("the run ended there: continue from one of its pauses")
        if not chosen.kept:
            raise ValueError("that moment came before the history was kept: its files are gone, so it can't")
        if chosen.current:
            raise ValueError("the run is at that moment now")
        return chosen

    def continue_from(self, name: str, moment: str) -> DocumentRun:
        """The run back at an earlier (or another version's) pause, its files as they were there: a new
        version starts, and the one it leaves is kept, its files saved first. The pause then waits, for
        the stand-in's runs too: whoever went back did so to answer it differently (2026-12-24)."""
        self.check_continue(name, moment)
        folder = self.run(name).folder
        files = RunFiles(folder)
        files.save(self.checkpoint(self._graph.get_state(self.config(name)).config))
        with Working(folder):
            files.restore(moment)
            self._graph.invoke(None, self.origin(name, moment))  # the pause asks again, as a new checkpoint
        self.keep(name)
        return self.run(name)

    def origin(self, name: str, moment: str) -> Any:
        """The configuration to continue from a moment with. A version's first pause is a copy ("fork") of
        the one it was continued from, and LangGraph makes no new copy of a copy: the run stayed where it
        was, its folder already put back (2026-12-23). So it is continued from the original, same state."""
        config: Any = {"configurable": {"thread_id": name, "checkpoint_id": moment}}
        snapshot = self._graph.get_state(config)
        while (snapshot.metadata or {}).get("source") == "fork" and snapshot.parent_config:
            config = snapshot.parent_config
            snapshot = self._graph.get_state(config)
        return config

    @staticmethod
    def current(run: DocumentRun, details: str) -> str:
        """The sources question with the reading list as the folder holds it now (papers fetched by hand
        since the run paused), not as it was found."""
        listed = DocumentImport.refresh(run.sources) if run.sources.is_dir() else None
        if listed is None or not run.listing or run.listing not in details:
            return details
        own = DocumentImport.unlisted(run.sources)
        added = f"\nAlso in the folder, added by you: {', '.join(f'`{n}`' for n in own)}\n" if own else ""
        return details.replace(run.listing, listed.render() + added)

    def failed(self, name: str) -> str | None:
        """Where and why a run stopped on an error (nothing is waiting, yet a step is still to run)."""
        snapshot = self._graph.get_state(self.config(name))
        if not snapshot.next or any(task.interrupts for task in snapshot.tasks):
            return None
        if self.running(name):
            return None  # in progress in another process, not stopped
        errors = [f"{task.name}: {task.error}" for task in snapshot.tasks if task.error]
        return errors[0] if errors else f"{snapshot.next[0]}: stopped before it finished"

    def step(self, name: str) -> str | None:
        return next(iter(self._graph.get_state(self.config(name)).next), None)

    def running(self, name: str) -> bool:
        return Working(self.run(name).folder).active()

    def run(self, name: str) -> DocumentRun:
        snapshot = self._graph.get_state(self.config(name))
        if not snapshot.values:
            raise ValueError(f"no run named {name!r}")
        return DocumentRun.model_validate(snapshot.values)

    def waiting(self, name: str) -> Question | None:
        snapshot = self._graph.get_state(self.config(name))
        for task in snapshot.tasks:
            for paused in task.interrupts:
                return Question.model_validate(paused.value)
        return None

    def spent(self, name: str) -> float:
        return self._stages.spending.spent(self.run(name))

    def view(self, name: str) -> RunView:
        run, question, running = self.run(name), self.waiting(name), self.running(name)
        if question is not None and question.title == self.SOURCES_QUESTION and not running:
            # not while a step runs: refreshing writes the reading list into the sources folder, and going
            # back to an earlier pause was deleting that folder then ("Directory not empty", 2026-12-10)
            question = question.model_copy(update={"details": self.current(run, question.details)})
        return RunView(
            run=run,
            spent=self.spent(name),
            question=question,
            failure=self.failed(name),
            running=running,
            step=self.step(name) if question is None else None,
        )

    def report(self, name: str) -> str:
        """The run for the user: where it is, what it cost, what happened, and what it waits for."""
        view = self.view(name)
        run, question, failure = view.run, view.question, view.failure
        lines = [
            f"{name}: {run.stage}, ${view.spent:.2f} of ${run.request.budget:.2f} spent",
            f"  topic: {run.request.topic}",
            *(f"  - {note}" for note in run.notes),
        ]
        if run.document is not None:
            lines.append(f"  document: {run.document}")
        if run.page is not None:
            lines.append(f"  page: {run.page}")
        if view.running:
            lines += ["", "RUNNING: a step is in progress; check again later (don't retry it)"]
        if failure is not None:
            lines += ["", f"STOPPED BY AN ERROR at {failure[:600]}", ""]
            lines.append(f"retry from that step: uv run agentswarm approve {name} --choice retry")
        if question is not None:
            lines += ["", f"WAITING: {question.title}", question.details, ""]
            lines.append(
                "answer: uv run agentswarm approve " + name + " --choice " + "|".join(question.choices)
            )
            if question.instructions:
                lines.append(
                    '  (with --choice revise: --drop N [N ...] unticks those findings, --add "..." adds an '
                    "instruction of yours)"
                )
            elif question.items:
                lines.append(
                    '  (with --choice yes: --drop N [N ...] leaves those out, --add "..." adds your own)'
                )
        return "\n".join(lines)

    def line(self, name: str) -> str:
        """One line per run, for `agentswarm runs`."""
        view = self.view(name)
        waits = f", waiting: {view.question.title.lower()}" if view.question is not None else ""
        if view.failure is not None:
            waits = ", stopped by an error (retry it)"
        if view.running:
            waits = ", running"
        run = view.run
        return f"{name:<28} {run.stage:<11} ${view.spent:.2f} of ${run.request.budget:.2f}{waits}"

    def exists(self, name: str) -> bool:
        return bool(self._graph.get_state(self.config(name)).values)

    def runs(self) -> list[str]:
        """Under the checkpointer's own lock: the studio's requests share one connection, and this query run
        beside one of LangGraph's read a row as None (2026-11-25: the studio's index failed with "no run
        named None" while a run's panel refreshed)."""
        try:
            with self._saver.lock:
                rows = self._db.execute(self.THREADS).fetchall()
        except sqlite3.OperationalError:  # no run yet: the table doesn't exist
            return []
        return [str(row[0]) for row in rows if row[0] is not None]

    def close(self) -> None:
        self._db.close()
