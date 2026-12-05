"""One project with its north star: the board, the repository, its teams and its gates, wired together."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Protocol, Self

from agentswarm.board.artifacts import ArtifactFactory
from agentswarm.board.blackboard import Blackboard, BoardViews
from agentswarm.board.claims import ClaimRegistry
from agentswarm.board.context import ContextBuilder
from agentswarm.board.eventlog import SqliteEventLog
from agentswarm.board.spend import SpendLedger
from agentswarm.control.budget import Budget
from agentswarm.control.limits import SharedSpend
from agentswarm.control.outcomes import OutcomeRecorder
from agentswarm.control.router import FindingRouter
from agentswarm.control.scheduler import Scheduler
from agentswarm.control.supervisor import Supervisor
from agentswarm.control.worklist import Worklist
from agentswarm.core.clock import Clock, SystemClock
from agentswarm.core.config import ClaimsConfig, ProjectConfig, RetrievalConfig, ReviewConfig, SpendLimits
from agentswarm.core.domain import Artifact, Level, OverBudget, ProjectId, TeamName, Usage
from agentswarm.evaluation.questions import HiddenQuestions, QuestionProgress, QuestionScore
from agentswarm.evaluation.redteam import DocumentRedTeam
from agentswarm.evaluation.score import Measure, Progress
from agentswarm.gating.checks import CheckSet, CommandCheck, RatchetCheck, TutorialCheck
from agentswarm.gating.gate import Gate
from agentswarm.gating.join import JoinPromoter
from agentswarm.gating.promotion import Promoter, PromotionLoop
from agentswarm.gating.publication import LevelPublisher
from agentswarm.gating.train import TrainPromoter
from agentswarm.jev.client import JevClient
from agentswarm.judging.deciders import Decider, FallbackDecider, JevDecider, LLMDecider
from agentswarm.judging.decisions import DecisionStore, SqliteDecisions
from agentswarm.judging.judgement import Judgements, ModeTable
from agentswarm.judging.judges import JudgeCatalog
from agentswarm.llm.embeddings import LangChainEmbedder
from agentswarm.llm.models import ChatModels
from agentswarm.llm.workers import LangChainWorkers, Meter, Worker, WorkerProvider
from agentswarm.retrieval.passages import PassageIndex
from agentswarm.teams.campaign import Campaign
from agentswarm.teams.catalog import TeamCatalog, TeamResources
from agentswarm.teams.claims import ClaimChecker, Retrieved, SourceText, WholeParts
from agentswarm.teams.hardening import Hardener
from agentswarm.teams.referee import Referee
from agentswarm.teams.review import ReviewCampaign
from agentswarm.teams.runner import TeamRunner
from agentswarm.teams.specifier import Briefer, Specifier
from agentswarm.workspace.git import Git, Repository
from agentswarm.workspace.lock import RootIdentity, RootLock
from agentswarm.workspace.sandbox import Sandboxes


class StillBusy(RuntimeError):
    """The project was still taking actions when the round limit was reached."""


class Closeable(Protocol):
    def close(self) -> None: ...


@dataclass(frozen=True)
class ProjectServices:
    """The collaborators a project is built from. Defaults are the real ones; tests replace what they need."""

    teams: TeamCatalog = field(default_factory=TeamCatalog.standard)
    judges: JudgeCatalog = field(default_factory=JudgeCatalog.standard)
    workers: WorkerProvider | None = None  # None: the configured models, through LangChain
    decider: Decider | None = None  # None: Jev, built only if some gate has a judge
    decisions: DecisionStore | None = None  # None: decisions.sqlite in the project root
    clock: Clock = field(default_factory=SystemClock)
    lease: timedelta = timedelta(minutes=10)
    scheduler: Scheduler | None = None  # shared by several projects in one process (agentswarm swarm)
    settle_plans: bool = True  # False: plan outcomes come from outside, e.g. a comparison's hidden tests
    # Machine-wide spending limits (~/agentswarm-data/limits.yaml); None: none
    limits: SpendLimits | None = field(default_factory=SpendLimits.load)


class Project:
    """Layout on disk under `root`: blackboard.sqlite, decisions.sqlite, repo/ and worktrees/."""

    def __init__(
        self,
        config: ProjectConfig,
        board: Blackboard,
        repository: Repository,
        runners: list[TeamRunner],
        promoters: list[PromotionLoop],
        decisions: DecisionStore,
        artifacts: ArtifactFactory,
        supervisor: Supervisor,
        owned: list[Closeable],
        outcomes: OutcomeRecorder | None = None,
        worklist: Worklist | None = None,
        campaigns: Sequence[Campaign] = (),
        progress: Measure | None = None,
        specifier: Specifier | Briefer | None = None,
        worker_for: Callable[[str, str], Worker] | None = None,
        budget: Budget | None = None,
    ) -> None:
        self._budget = (
            budget  # this project's and the machine's spending limits, as every model call meets them
        )
        self._worker_for = worker_for  # a metered worker for one of the project's models, by name and role
        self._specifier = specifier  # drafts the specification from the goal before anything is built
        self._worklist = worklist
        self.progress = progress  # the definition of done as numbers: tests or hidden questions
        self._campaigns = tuple(campaigns)  # red teams and reviewers, attacking once the builders are idle
        self.config = config
        self.board = board
        self.repository = repository
        self._runners = runners
        self._promoters = promoters
        self.decisions = decisions
        self._owned = owned  # resources this project opened, closed with it
        self._artifacts = artifacts
        self._router = FindingRouter(board, self._artifacts, config.levels)
        self._publisher = LevelPublisher(board, repository)  # settles branch moves a crash interrupted
        self._supervisor = supervisor
        self.outcomes = outcomes or OutcomeRecorder(board, {}, {})  # settles routed calls for the ledger

    @classmethod
    def open(cls, config: ProjectConfig, root: Path, services: ProjectServices | None = None) -> Self:
        """Open the project at `root`, creating its log and repository on first use."""
        services = services or ProjectServices()
        cls.validate(config, services)  # before anything touches the disk
        root.mkdir(parents=True, exist_ok=True)
        owned: list[Closeable] = [RootLock.acquire(root)]
        try:
            RootIdentity(project=config.project, levels=tuple(config.levels.levels)).claim(root)
            return cls._build(config, root, services, owned)
        except BaseException:
            for resource in reversed(owned):  # whatever was opened before the failure
                resource.close()
            raise

    @staticmethod
    def validate(config: ProjectConfig, services: ProjectServices) -> None:
        """Every team and judge the configuration names exists (CODEX_AUDIT.md F15)."""
        unknown = [t.use for t in config.teams if not services.teams.knows(t.use)]
        if unknown:
            raise ValueError(f"unknown teams {unknown}; known: {services.teams.names()}")
        named = [g.judge for g in config.gates if g.judge] + [
            t.relevance for t in config.teams if t.relevance
        ]
        for judge in named:
            services.judges.get(judge)  # raises, naming the known judges
        worklist = config.worklist
        if worklist is not None:
            check = config.checks.get(worklist.check)
            if check is None or check.ratchet is None:
                raise ValueError(
                    f"worklist.check {worklist.check!r} must name a check with `ratchet: <level>`"
                )

    @classmethod
    def _build(
        cls, config: ProjectConfig, root: Path, services: ProjectServices, owned: list[Closeable]
    ) -> Self:
        clock, lease = services.clock, services.lease
        log = SqliteEventLog(root / "blackboard.sqlite", ProjectId(config.project), clock)
        owned.append(log)
        board = Blackboard(log)
        claims = ClaimRegistry(board, clock)
        repository = Repository.open_or_create(
            root / "repo", root / "worktrees", config.levels, Git(), config.seed
        )
        contexts = ContextBuilder(board, repository, config.north_star)
        sandbox = Sandboxes.build(config.sandbox)
        if services.scheduler is not None:
            sandbox = services.scheduler.throttle(sandbox)
        checks = CheckSet(config.checks, sandbox)
        shared = SharedSpend(services.limits, clock) if services.limits is not None else None
        if shared is not None:
            owned.append(shared)
        accounts = {name: model.account for name, model in config.models.items()}
        budget = Budget(
            config.budgets.usd_per_day,
            clock,
            config.budgets.reserve_usd,
            shared,
            frozenset(accounts.values()),
        )

        decisions = services.decisions
        if decisions is None:
            decisions = SqliteDecisions(root / "decisions.sqlite")
            owned.append(decisions)
        decider = services.decider
        decomposes = any(t.use in TeamResources.PLANNERS for t in config.teams)
        judged_gates = any(g.judge for g in config.gates)
        relevance_filters = any(t.relevance for t in config.teams)
        routes = any(t.routing for t in config.teams)
        needs_judges = judged_gates or relevance_filters or decomposes or routes
        workers = services.workers or LangChainWorkers(ChatModels(config.models))
        model_ids = {name: model.model for name, model in config.models.items()}
        ledger = SpendLedger(board, shared, config.project, accounts, budget, model_ids)  # admits every call
        if decider is None and needs_judges:
            jev = JevClient.from_env(config.jev.model, config.jev.timeout_s)
            owned.append(jev)
            decider = JevDecider(jev, services.scheduler.jev if services.scheduler is not None else None)
            if config.jev.fallback is not None:
                fallback = config.models[config.jev.fallback]
                meter = ledger.meter("jev-fallback", config.jev.fallback, fallback.usd_per_million)
                llm = LLMDecider(workers.worker(config.jev.fallback, 3, meter), fallback.model)
                decider = FallbackDecider(decider, llm)

        def jev_spend(by: str, model: str, usage: Usage) -> None:
            ledger.record(by, model, usage, config.jev.usd_per_million)

        judgements = Judgements(
            services.judges, decider, decisions, ModeTable.of(config.jev), clock, jev_spend
        )

        artifacts = ArtifactFactory(board, config.levels)
        indexes = cls.indexes(root, owned)
        resources = TeamResources(
            workers,
            checks,
            judgements,
            artifacts,
            config.levels,
            [t.use for t in config.teams],
            lambda team, model: ledger.meter(team, model, config.models[model].usd_per_million),
            {name: model.model for name, model in config.models.items()},
            config.project,
            {name: model.usd_per_million for name, model in config.models.items()},
            indexes,
        )
        runners = [
            TeamRunner(
                services.teams.build(team, resources),
                board,
                claims,
                repository,
                contexts,
                clock,
                lease,
                budget,
                services.scheduler,
                ProjectId(config.project),
                team.parallel,
            )
            for team in config.teams
        ]
        promoters: list[PromotionLoop] = []
        gates: dict[Level, Gate] = {}
        for gate_config in config.gates:
            judgement = (
                judgements.build(gate_config.judge, gate_config.thresholds) if gate_config.judge else None
            )
            gate = Gate.from_config(gate_config, checks, judgement)
            gates[gate.from_level] = gate
            if gate_config.from_level == config.levels.lowest:
                promoters.append(Promoter(gate, board, claims, repository, contexts, clock, lease))
            else:
                requires = [TeamName(team) for team in gate_config.requires]
                promoters.append(
                    TrainPromoter(gate, requires, board, claims, repository, contexts, clock, lease)
                )
        if decomposes:
            join = judgements.build("JoinCheck")
            promoters.append(
                JoinPromoter(config.levels, gates, join, board, claims, repository, contexts, clock, lease)
            )
        drift = judgements.build("DriftCheck") if decider is not None else None
        supervisor = Supervisor(config, board, repository, decisions, drift, clock, budget)
        outcomes = OutcomeRecorder(board, resources.routers, resources.model_ids, services.settle_plans)
        worklist = None
        if config.worklist is not None:
            check = checks.check(config.worklist.check)
            assert isinstance(check, RatchetCheck)  # checked by validate()
            worklist = Worklist(board, artifacts, repository, config.levels, check, config.worklist)

        def metered(team: str, model: str) -> Meter:
            return ledger.meter(team, model, config.models[model].usd_per_million)

        progress: Measure | None = None
        if config.score is not None:
            progress = Progress(config, config.score, repository.path, sandbox)
        elif config.questions is not None:
            asked = config.questions
            score = QuestionScore(
                workers.worker(asked.reader, 1, metered("reader", asked.reader)),
                workers.worker(asked.grader, 1, metered("grader", asked.grader)),
                asked.votes,
            )
            questions = HiddenQuestions(asked.path.expanduser())
            progress = QuestionProgress(questions, score, repository, config.levels.base)
        specifier: Specifier | Briefer | None = None
        if config.brief is not None:
            briefing = config.brief
            specifier = Briefer(
                briefing,
                board,
                repository,
                config.levels,
                artifacts,
                workers.worker(briefing.model, 1, metered("briefer", briefing.model)),
            )
        if config.specify is not None:
            specifying = config.specify
            reference = specifying.reference.expanduser().read_text() if specifying.reference else ""
            specifier = Specifier(
                specifying,
                config.north_star,
                board,
                repository,
                config.levels,
                workers.worker(specifying.model, 1, metered("specifier", specifying.model)),
                workers.worker(specifying.answerer, 1, metered("user", specifying.answerer))
                if specifying.answerer is not None
                else None,
                reference,
            )
        campaigns: list[Campaign] = []
        if config.hardening is not None:
            hardening = config.hardening

            red_team = workers.worker(
                hardening.model, hardening.max_model_calls, metered("red_team", hardening.model)
            )
            referee_worker = workers.worker(hardening.referee, 3, metered("referee", hardening.referee))
            referee_id = config.models[hardening.referee].model
            # A plain run of the test command, for the red teams' scratch tests and the mutants: a ratchet
            # check compares with the level, which is not what a single scratch test needs
            check = CommandCheck(hardening.check, config.checks[hardening.check], sandbox)
            # The same tests test by test, against the base level: to see what a red team fix broke
            review = RatchetCheck(
                hardening.check, config.checks[hardening.check], config.levels.base, sandbox
            )
            hardener = Hardener(
                hardening,
                config.north_star,
                board,
                repository,
                config.levels,
                artifacts,
                red_team,
                Referee(referee_worker, referee_id, (hardening.spec,)),
                check,
                budget,
                progress,
                review,
            )
            campaigns.append(hardener)
        if config.review is not None:
            reviewing = config.review
            reviewer = workers.worker(
                reviewing.model, reviewing.max_model_calls, metered("reviewer", reviewing.model)
            )
            judge = workers.worker(reviewing.referee, 3, metered("referee", reviewing.referee))
            runs = checks.check(reviewing.runs) if reviewing.runs is not None else None
            if runs is not None and not isinstance(runs, TutorialCheck):
                raise ValueError(f"review.runs names {reviewing.runs}, which isn't a tutorial check")
            campaigns.append(
                ReviewCampaign(
                    reviewing,
                    config.north_star,
                    board,
                    repository,
                    config.levels,
                    artifacts,
                    reviewer,
                    Referee(judge, config.models[reviewing.referee].model, ()),
                    budget,
                    progress,
                    cls.claim_checker(reviewing.claims, indexes, workers.worker, metered),
                    cls.finding_referee(reviewing, config, workers.worker, metered),
                    DocumentRedTeam(
                        workers.worker(reviewing.whole.model, 1, metered("red-team", reviewing.whole.model))
                    )
                    if reviewing.whole is not None
                    else None,
                    runs,
                )
            )
        return cls(
            config,
            board,
            repository,
            runners,
            promoters,
            decisions,
            artifacts,
            supervisor,
            owned,
            outcomes,
            worklist,
            campaigns,
            progress,
            specifier,
            lambda model, role: workers.worker(model, 1, metered(role, model)),
            budget,
        )

    @staticmethod
    def finding_referee(
        review: ReviewConfig,
        config: ProjectConfig,
        worker: Callable[[str, int, Meter], Worker],
        metered: Callable[[str, str], Meter],
    ) -> Referee | None:
        """The referee for findings that aren't cited statements, when the review names its own."""
        name = review.finding_referee
        if name is None:
            return None
        return Referee(worker(name, 3, metered("referee", name)), config.models[name].model, ())

    @staticmethod
    def indexes(root: Path, owned: list[Closeable]) -> Callable[[RetrievalConfig], PassageIndex]:
        """The project's passage index (retrieval.sqlite in its root, keeping passages and embeddings), opened
        once for whichever of the claim checker and the writers asks for it first."""
        opened: dict[tuple[str, str, str], PassageIndex] = {}

        def index(config: RetrievalConfig) -> PassageIndex:
            key = (config.embeddings, config.query_prefix, config.document_prefix)
            if key not in opened:
                opened[key] = PassageIndex(LangChainEmbedder(*key), root / "retrieval.sqlite")
                owned.append(opened[key])
            return opened[key]

        return index

    @staticmethod
    def claim_checker(
        config: ClaimsConfig | None,
        indexes: Callable[[RetrievalConfig], PassageIndex],
        worker: Callable[[str, int, Meter], Worker],
        metered: Callable[[str, str], Meter],
    ) -> ClaimChecker | None:
        """The `claims` perspective's checker: a cheap model, on each claim's cited part whole or on the
        passages hybrid search finds."""
        if config is None:
            return None
        source_text: SourceText = WholeParts()
        if config.retrieval is not None:
            source_text = Retrieved(indexes(config.retrieval), config.retrieval.k)
        return ClaimChecker(
            worker(config.model, 3, metered(ReviewCampaign.CLAIM_CHECKER, config.model)), source_text
        )

    def worker(self, model: str, role: str) -> Worker:
        """One of the project's models as a worker whose spend is recorded under `role` (a tool beside the
        teams, such as a citation audit)."""
        if self._worker_for is None:
            raise ValueError("this project hands out no workers")
        return self._worker_for(model, role)

    def create_artifact(self, task: str, created_by: TeamName = TeamName("human")) -> Artifact:
        """Put a new artifact on the board at the lowest level, with the next free id."""
        return self._artifacts.create(task, created_by)

    async def step(self) -> int:
        """Run every team, gate and controller (outcome recorder included) once. Returns the actions taken."""
        actions = 0
        try:
            if self._specifier is not None and not self._specifier.done():
                return await self._specifier.step()  # nothing is planned or built before the specification
            for runner in self._runners:
                actions += await runner.step()
            for campaign in self._campaigns:  # red teams and reviewers attack once the builders are idle
                actions += await campaign.step()
        except OverBudget:
            # A model call outside a team's action (the specification, a campaign) didn't fit the budget:
            # the controllers below still run, so the supervisor reports it (audit A03).
            pass
        # Gates, the router and the supervisor block (git, sandboxes, synchronous Jev): in a thread, so other
        # projects in the same process keep going meanwhile.
        actions += await asyncio.to_thread(self._publisher.recover)
        for promoter in self._promoters:
            actions += await asyncio.to_thread(promoter.step)
        actions += await asyncio.to_thread(self._router.step)
        if self._worklist is not None:
            actions += await asyncio.to_thread(self._worklist.step)
        actions += await asyncio.to_thread(self._supervisor.step)
        actions += await asyncio.to_thread(self.outcomes.step)
        return actions

    def held(self) -> str | None:
        """Why no more work may start today (this project's budget, or a machine-wide limit), or None: a run
        that went idle for this reason stopped short, it didn't finish (2026-11-10: the daily limit refused
        the last section of an LLM-scaling analysis, and the pipeline went on as if it were written)."""
        return self._budget.reason(self.board.current()) if self._budget is not None else None

    async def run_until_idle(self, max_rounds: int = 50) -> int:
        """Step until a round takes no action. Returns the number of rounds that took action."""
        for round in range(max_rounds):
            if await self.step() == 0:
                return round
        raise StillBusy(f"project {self.config.project!r} still busy after {max_rounds} rounds")

    def views(self) -> BoardViews:
        return self.board.current()

    def close(self) -> None:
        for resource in reversed(self._owned):
            resource.close()
