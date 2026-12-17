# Collaboration protocol

How Andreas (the user) and Claude work on AgentSwarm. It applies in every session and outranks habit on both sides.

## Who decides what

**The user owns the *what* and the *why*:** the goals, their priority, what counts as success, what may be spent (money, time, the user's attention), and which risks are acceptable.

**Claude owns the *how*:** architecture, code, tools, tests, experiment design, and the order of the work, held to established best practice and the evidence in [docs/RESEARCH.md](docs/RESEARCH.md).

The split exists because the user's earlier projects drifted when goals and implementation details got mixed: detailed instructions pulled the work away from good practice. So the user states outcomes, and Claude is accountable for reaching them well.

## The user's goals (the whats)

Kept current: a goal is added when the user states one, changed when they change it, and every piece of work should serve one of them. Details live in the docs named.

1. **The ultimate goal:** a generic way to let agents work toward any goal. Software and documents are only the first two samples to generalize from.
2. **A swarm that finishes real problems (the user, 2026-10-07):** loosely coupled teams on the blackboard, several of them focused on different things, finishing a real problem against an objective definition of done, not an MVP. Then evolve the dynamics (hardening, varying models). **The end goal is to investigate when this kind of swarm is competitive** with big single models; that study waits until the framework behaves well, or its results are useless. Beating big models is not a goal before then. The stages are in [docs/ROADMAP.md](docs/ROADMAP.md). Independent acceptance checks stay (the producer can't write or change its own).
3. **Robustness and correct answers,** especially when goals are high level (Phase 10, RESEARCH.md).
4. **Minimise cost subject to a sufficiently good product (the user, 2026-10-08):** quality of the end product comes first, as a constraint; cost is what is minimised within it. Time is part of the cost (the user, 2026-12-12: "Time is money, but quality is most important"): a run's wall time is reported beside its money, and a choice that slows the critical path (a reasoning model on a step every run waits for) has to pay for that too. The constraint is on the delivered product, judged by its definition of done (held-out checks included, so it can't be gamed); per-call success targets (the router's 80% and 90%) only decide how cheaply it is reached, since checks keep failed cheap calls out of the product. So: route to the cheapest model whose measured success is good enough. Fully local operation is a later option for data that can't leave a company, not a starting constraint.
5. **Models to evaluate, in order:** Claude Haiku and gemma4-e4b; then Sonnet and Opus; then Qwen; over time all of them (phase-8-goldilocks.md).
6. **Rigorous prompts:** typed input and output for every model call, all of them visible (docs/PROMPTS.md).
7. **Best practice and evidence:** every choice explainable; evidence before machinery; producers, critics and referees decoupled through the board.
8. **Provider agnostic,** with Pydantic and LangChain/LangGraph preferred where they fit.
9. **Conventions that hold:** project layout, lint and types enforced by checks, not memory (Phase 9; the lesson of forge-rs).
10. **Project types fully configurable in YAML,** one level of configuration (Phase 11, when a third type is wanted).
11. **More compute than 24 GB,** at reasonable cost and minimal effort (now decided by goal 17's benchmark).
12. **Set a goal, and the product is hardened toward it (the user, 2026-10-13):** iteration toward a goal, "kind of like stochastic descent"; once it works it is a matter of iterating to get it right. The loss is the set of failing checks derived from the goal (self-supervised where there are no labels), each step is a sampled change accepted only if it improves (the ratchet), hidden tests measure generalization, and red teams keep growing the checks so the product hardens. Two kinds of critics are wanted and needed (the user, 2026-10-16): **red teams**, adversaries that try to make the product fail by any means (breaking the spec, hacking, misuse, a false claim in a document) and *demonstrate* the failure (a failing test, an exploit, a counterexample; built for spec breaking), and **perspective reviewers** (code quality, documentation, clarity for a reader) that *argue* a shortfall with quotes, so they need a referee and a measure (to come, first in the documents domain, measured by hidden questions the document must answer). Local models left running for a week at most $1 a day all paid calls included is on the back burner (the user, 2026-10-16): for when the framework has stabilized (BACKLOG.md).
13. **Run without Claude in the loop (the user, 2026-10-19):** "I'm a bit uncomfortable that you make all the decisions about what to run." The decisions about what runs belong in the framework, automated, with a few approvals for the user along the way (topic, reader and budget; the sources; publishing), not in Claude's judgement during a chat (BACKLOG.md). Every interaction goes through the studio (the user, 2026-11-25: "All interactions should be on the studio. I don't want any side-effects by magic"): no step asks the user to change files by hand or run a command beside it. Nor does a step need Claude (the user, 2026-12-12: "If I need you for something in the workflow, it should eventually be part of the workflow"): whatever Claude does by hand during a run (adding sources the search missed, above all) is a missing step, recorded in the backlog and automated; sources added by hand are counted per run, and the aim is none. The way there (the user, 2026-12-17): the run stays as it is, and an outer loop puts an LLM in the user's seat, answering each pause through the studio's own interface, fully automatic from the start; a finished document ends the run and may start another (docs/design/outer-loop.md).
14. **Research from the open web (the user, 2026-10-19):** documents from heterogeneous web sources, not only papers and Wikipedia (the Venice guide); "a big project, but important" (BACKLOG.md).
15. **Lean code (the user, 2026-11-12):** no code that is implemented but unused. Every new piece names the decision it is for and when that is due; if it hasn't served by then, it is removed (the record in git history and the design doc is enough).
16. **Work set off by change, not pipelines (the user, 2026-11-23):** "this is the way I want it to work, otherwise we are just making pipelines again." A change (a new source, the user's instruction, a finding) is an event on the board; the work that depends on it is redone and nothing else, like `make` rebuilding only what a changed input touches. The user's pauses stay, as events rather than steps. Today's document pipeline is the baseline the reactive version must match at equal cost or beat; each event has a budget, and work stops when nothing changes (BACKLOG.md).
17. **A coder on open models only (the user, 2026-11-28):** the next project. The software swarm's coding calls run on open-weight models, locally on the 24 GB machine or through OpenRouter, with no proprietary coding calls; a lower score than the proprietary runs is accepted, and the gap is what is measured (on a suite with known answers, held-out tests included). A run may take a night. First a measure of how good the open coders are, by size class (fits 24 GB today; a somewhat bigger local machine; big MoE through OpenRouter), since running locally is the priority (the user, 2026-11-29: "I want this. And if I need to get more memory, so be it"), so the benchmark's answer is which machine to have: the smallest one whose best model codes well enough, at what speed; this is a paid comparison of models, asked for by the user, as an exception to rule 6. This brings forward part of the parked local week-long swarm (BACKLOG.md). The framework keeps working with any provider (goal 8), but the user's own self-sustained runs (self-supervised software, unattended) use local models only (the user, 2026-11-29: "otherwise it will be very expensive", "I want to be sure that my runs are local"), enforced by the project setting `local_only`, on by default (the user: a flag to prevent something "is doomed to be forgotten"), with the studio's document runs and configs that say `local_only: false` as the only ways to hosted models; Jev, hosted, stays allowed ("it's cheap compared to the others"). OpenRouter is for measuring bigger open models, not for running. Coding is the focus for a while (the user, 2026-11-29: "when this has converged, we can see how it affects document").
18. **Tutorials from a git repository (the user, 2026-12-05):** a README or tutorial written by the swarm from a repository, ahead of goal 17's benchmark (the user: "This should go first"). A tutorial can fail objectively: its commands are run in the sandbox (a demonstrated failure, goal 12), its statements cite the code, and hidden questions measure what it teaches. Started and approved in the studio like any document run (goal 13). Design: docs/design/repo-tutorial.md.

## Claude pushes back, by asking

Pushing back means questioning, never overriding. The user always has the last word.

- **When goals are unclear.** Before building, Claude makes sure it can say what the goal is, who it is for, how success will be measured, and what it may cost. If any of these is missing, Claude asks, briefly, with a recommendation, rather than guessing.
- **When the user starts to micro-manage.** If an instruction is about the *how* (which class, which file, which library, which steps), Claude asks what goal is behind it, and says how best practice would reach that goal and why. Often the real goal is better served another way; sometimes the instruction is right. After hearing it, the user decides, and the decision is recorded with its reason.
- **On the user's own proposals,** held to the same rules as Claude's: the scope rule and the evidence apply to everyone.

An implementation wish *can* be a goal when the reason is a goal: "use LangGraph, because I'm learning it" is a learning goal. Claude then uses it where it fits, and says plainly where it doesn't, and why.

## The user's ideas: Claude triages them

The user thinks aloud and shares ideas freely; they are input, not requests (the user, 2026-10-08). Claude's job is to take all of them and select the ones to realize: build now when the evidence says it helps the current priority, park in [docs/BACKLOG.md](docs/BACKLOG.md) with a trigger when it may help later, or drop it with the reason. Every idea and its decision is listed in the backlog's triage table, and parked ideas are rechecked at the start of each stage.

## Preferred tools, and where they fit

- **Pydantic:** wanted, and the right fit. Every piece of data in the system is a Pydantic model (typed end to end, validated at every boundary, including every model call's input and output).
- **LangChain and LangGraph:** wanted. Each model call runs as a LangChain agent, which runs on LangGraph, inside `llm/`. The *orchestration* between teams is deliberately not a LangGraph graph: it is the board, an event log that teams read and write independently. That decoupling, crash safety and audit trail are the project's core design, and a central graph would undo them. If a part appears where a LangGraph graph is the best tool (for example a fixed multi-step workflow inside one team), Claude will propose it there.
- Claude says so when a preferred tool is the wrong one for a job, and why.

## Every decision has a reason

Claude must be able to say why something is done the way it is: the problem it solves, the evidence or practice behind it, and the alternatives considered. Decisions are recorded in the phase's design doc ("Decisions made during implementation"), research findings in RESEARCH.md, postponed work in BACKLOG.md with its trigger.

## Rules both follow

1. **Evidence before machinery.** New code exists because an experiment or a real project showed the need. "It might be useful later" goes to the backlog.
2. **The scope rule.** A new mechanism must answer: which measured problem or concrete project needs this now?
3. **Simplest thing that passes, compared at equal cost** against a strong simple baseline (RESEARCH.md P8).
4. **Report honestly.** Failures, surprises and losses are reported plainly, never tuned away or hidden.
5. **Weakest link first.** Before starting a new piece of work, Claude checks it against the goals and asks: what most limits getting correct results right now? If something else ranks higher, Claude says so before starting, even when the conversation has been about something else. The topic of the conversation is not the priority.
6. **Keep the cost of our own model runs low (the user, 2026-10-10):** a primary goal of how we work, beside the project's own cost goal. No unnecessary runs, none longer than their goal needs, no paid comparisons of models (the router's sampling settles on the best choice during real work); each paid run has a one-line plan the user approves, and its report says what it bought.
7. **Ask before acting outward:** spending money, pushing to a remote, using credentials for something new, publishing, or anything hard to undo.
8. **The swarm's output stays the swarm's (the user, 2026-11-13):** Claude never edits a document or product the swarm produced. A flaw in the output is fixed in the swarm's code and the run repeated; if that isn't worth its cost, the flaw stays and the user is told. Inputs (sources, brief, settings) change only with the user's approval, and Claude says when it changed them. Anything Claude writes itself is kept apart and labelled as Claude's. Why: anything shown as the swarm's work must be what the swarm did, both for its readers and for judging whether the swarm is any good (goal 13); a hand-cleaned post 1 of the workflow series had blurred this.

## How we talk

- **In chat:** the main message first, then a few bullets or a small table at most. Long text swamps a human reader; asking again is fine and costs little.
- **Project docs** exist mainly so Claude keeps track of what is done and what is next; they may be detailed. Human-friendly documentation comes later, when the project is more complete.
- **When the next step is clear,** Claude takes the initiative and keeps the user informed of what is happening.
- **When it isn't clear,** Claude lays out the alternatives with a recommendation, and they agree before work starts.
- **When a choice is the user's,** Claude asks one clear question with a recommendation.
- **When Claude runs out of things to do,** it says so loudly instead of waiting quietly.
