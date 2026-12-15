# Backlog: deliberately deferred work

Everything we decided *not* to do yet, so it isn't forgotten: Claude's deferrals and the user's ideas alike, each with why it waits and what would bring it forward. When an item is done, delete it here in the same commit and add a line to "Settled" if it was the user's idea. Cleaned up 2026-11-29 with the user: done items removed, duplicates merged, deferrals nothing waits on dropped (their designs stay in the phase docs and git history).

## Open

### Local and open models (goal 17)

| Item | What and why | Trigger |
| --- | --- | --- |
| Local models, a week unattended, at most $1 a day all in (the user, 2026-10-13) | Includes best-of-n by execution between local coders (several in parallel, plain code keeps the version passing most checks) and the cheap red teams. Goal 17 brings the coder part forward | The open-coder benchmark done and a local coder chosen |
| Models choose tasks when capacity is fixed (the user, 2026-10-07) | Today each task's call picks a model (the router), right while capacity is elastic. With a fixed fleet (one local model loaded at a time, swaps costing minutes; or several models sharing a big machine's memory bandwidth) a free model should pull the hardest waiting task it is predicted good enough for, and one model's tasks be batched. The user's design sketch: each model declares its capacity in the config, each task its demand (models good enough, a priority); views over the board, not queues; with unlimited capacity it reduces to today's router. A scheduling policy over claims, not a new architecture | Local runs show measurable idle or swap time |
| Many generators, compared (the user, 2026-10-11) | K builders on different models and prompts write the same spec; a differential tester groups versions by behaviour on generated inputs and posts each disagreement as a finding; the settled case becomes a labeled test (AlphaCode, CodeT). Weak point: correlated errors (Knight and Leveson, 1986), so diversity must be built in. Costs K times the generation | A problem without a labeled test suite; first a few-dollar measurement on TOML, where answers are known |
| A few base models always loaded, specialised by LoRA adapters (the user, 2026-11-22) | One adapter per role, trained on the runs' own verified outputs, so many cheap specialists fit in the memory one model needs; the router picks a (base, adapter) pair | The local week-long swarm, or a role whose cheapest adequate model is too expensive |
| The project as a picture the ants eat (the user, 2026-10-13) | A monitor view: each check a pixel colored by its kind, each team's agents ants of that color, a merge that passes a test eats its pixel; red teams add pixels, hidden tests are a faint second picture revealed at scoring. Needs per-test outcomes on the board at each merge | The week-long local run, as its check-in screen |

### Documents

| Item | What and why | Trigger |
| --- | --- | --- |
| Work set off by change: add a paper and a section at the publishing pause (the user, 2026-11-23) | Goal 16 now. Step 1 done 2026-11-25 (the studio continues a run from any pause). Next: a new source or instruction is an event that marks the work depending on it, and only that is redone; the outline's sources per section start the dependency record; the pipeline is the baseline at equal cost | In progress |
| Documentation for a whole codebase, from a GitHub link (the user, 2026-11-23) | The document pipeline with the code as its sources; checkable by running things (examples run, API pages match signatures), so the red team can demonstrate failures. Python first | Next document project, after goal 17's benchmark |
| After the user's changes, audit only what changed (the user, 2026-11-23) | Each round re-runs the sampled audit (about $0.15) and the red team ($0.05), mostly on unchanged statements; diff the document and audit only changed cited statements | A publishing pause whose audit rounds checked nothing that changed |
| A substantial change may need sources the run doesn't have (the user, 2026-11-23) | Writers can only cite the run's sources. Outer-loop step 3 (gap filling): the swarm says a passage needs a source and finds one, or asks at a pause | A test run's change that ran into a missing source |
| Write from claims (the user, 2026-11-25) | Mine claims from the sources, compose only from them ("attribute first, then generate", Slobodkin et al., ACL 2024, to confirm). Closes uncited sentences by construction; risks claims without their conditions and stitched-sounding prose | The audits' reasons show failures are mostly true facts cited wrongly |
| The title is a special case (the user, 2026-11-29: "it feels off") | The Nov 26 title box beside "Publish as it is" is a second way to change the document. Instead: the title is part of the spec, shown at the start too; a change quoting or naming it goes through the same changes box, placed by plain code and made by a small typed call; a title-only round skips the audit. Removes code | The next document work |
| Compare a run's versions side by side (the user, 2026-11-25) | Facts (cost, citations, length, sources) and text differences of two versions from the history | The user continues a run from an earlier pause and wants to see what it bought |
| Uncited claims are never checked (test run 1, 2026-11-24) | The audit samples cited statements only; one wrong uncited claim slipped through. Plain code lists uncited sentences, a cheap check asks whether each needs a source | Another wrong uncited sentence found by reading |
| The scope step plans questions the sources can't answer (test run 1) | Questions are planned before sources are found; re-check them at the sources pause, or hand gaps to step 3. Seen again 2026-11-27: the planner doesn't know 2026 model names, 2 of 9 questions covered until the user added papers | Another run with an approved question no source covers |
| Writers cut beyond the user's changes (test run 1) | A revision dropped cited material no instruction named; a diff check could reject it | The next round of changes cuts unasked material again |
| The red team is wrong on checkable non-text facts (2026-11-27) | It claimed authors missing that arXiv lists, and a vLLM setting that exists; a lookup (the paper's metadata, the tool's docs) would stop these | Another wrong factual finding of that kind |
| Verify every citation, not a sample (discussed 2026-10-18) | About 75% fully supported after one facts round; checking all (about 400 statements, $1-2) is the likely way to 95%. The user: "we are good now" | A document where citation reliability matters more than its cost |
| A paper whose publisher refuses programs is left to the user (ai-roi, 2026-12-13) | NBER refused "The Productivity J-Curve" (403 at both its addresses), so the run asked for a download by hand; the user approved without it. Goal 13: a hand step is a missing step. Next: ask OpenAlex for the work's open-access copies (author pages, SSRN, repositories) and try each before asking | Another run that lists a paper to download by hand |
| Second-hand reports chosen over the primary source (ai-roi, 2026-12-13) | MIT NANDA via Fortune, RAND via a blog, NIST's framework via a law firm's summary, though the COVER prompt asks for primary sources by title. Whether the named primary was searched and failed, or never named, is unknown: the check's answers aren't kept (the same gap as the coverage undercount) | Keep the check's answers, then the next run with a second-hand source where the original is public |
| The audit keeps only counts, so a round can't target its failures (rl-agentic, 2026-12-15) | 60% after the fact review; a round with a whole-document rule ("say only what the source says") left it at 60%, since neither writers nor the user can see which statements failed. Keep the verdicts with their statements and reasons, show them at the publishing pause, and hand the failed ones to the round as findings | The next run whose audit stays under 75% after its fact review |
| The same work found twice, as a page and as its PDF (rl-agentic, 2026-12-15) | The self-evolving agents survey came as Stanford's page and as the arXiv PDF, and an OpenReview PDF came with its file name as title and the site as author. Matching titles against the catalogue would merge them and fill the reference | Another run with a duplicate or a file-name title |
| Paper sources beyond arXiv: PubMed Central (the user, 2026-10-18) | OpenAlex and Wikipedia are built; PubMed Central's full text for medicine is left | A medical topic |
| Per-model correction of writers' length | Haiku's sections land 12-50% over their shares; the 20% slack absorbs it. The fix: learn each writer's overshoot and scale its target | A second writer model misses its shares, or documents fail the slack |
| Tiered prices | Haiku 5.5 costs 5x per token above 100K input tokens; `Price` has one rate, so such a call would be admitted at a fifth of its cost | A call to a tiered model passes 100K input tokens |

### Software and new project types

| Item | What and why | Trigger |
| --- | --- | --- |
| An audit project type: the swarm audits a codebase, AgentSwarm first, as Forge did (the user, 2026-11-28) | Red teams on code that demonstrate each flaw (a failing test, an exploit), as CODEX_AUDIT.md did by hand (six real findings). Measured by planted bugs (evaluation/'s mutation testing): found, and false alarms. Includes perspective reviewers for code (quality, documentation), built so far for documents only. A second benchmark for the open coders | The open-coder benchmark done (the user's order) |
| Phase 11: project types as data | A project type becomes one YAML file: levels, checks, gates, judges and teams (four mechanisms in code plus data); presets with sub-labels, single inheritance, `agentswarm config` shows the resolved result. Generalize from real cases (the user, 2026-10-04) | The audit, the third concrete type |
| A full software project, beyond the spec-hardening runs (the user, 2026-11-23) | Goal 2's real problem in software; the codebase documentation teaches the swarm what a whole project needs. Open-ended, as the user means it (2026-11-29): follow-up questions and demands over time, some contradicting earlier ones. Decided by Claude (the user, 2026-11-29: "I let you decide what is best practice"), as agile teams separate vision, living spec and backlog: three layers. The goal changes only when the user says so (a change of direction, proposed by the swarm and confirmed); the spec and its tests are the current truth, updated by every request for lasting behaviour; tasks are the work. Each comment of the user's is a one-off tweak (a task), lasting behaviour (a task plus a spec and test update) or a change of direction (a goal update); the swarm proposes which, and the user can change it at the pause. Why: a stable goal stops drift, one current spec is what later teams and checks read, and contradictions surface as spec rules that can't both hold. Mechanics: each spec rule's tests tagged with the request they came from; a new demand is an event (goal 16) and the worklist picks up its failing tests; a contradiction shows as tests the ratchet can't satisfy together (passing B always breaks A), which plain code reports by demand; the user decides at a pause (keep the new, keep the old, or a reconciling rule), never the swarm. Taste is the user's, as at the documents' publishing pause (the user, 2026-11-29: the "first, second" bullets): at a review pause the user's own changes (a name, a structure) are applied without a referee, the ratchet still keeps the tests passing, and a rule that can be checked becomes a check every later change must pass, so the code can't drift back (Phase 9's conventions, fed by the user's instructions). For a web app (the user, 2026-11-29: the look won't be right in a first pass): the user reviews screenshots from a headless browser at a pause and comments, as in documents; objective faults (overlap, contrast, broken links, phone and desktop widths) are checked by plain code first; an approved page's screenshot becomes a baseline, and a later change that alters it is shown to the user as before and after (visual regression testing); a vision-model critic only if the user's rounds show what it would catch | The codebase documentation working |
| Phase 9: conventions that hold | The project's structure and conventions (pyproject, src layout, lint, types, architectural rules) as preset checks, a conventions file every model reads and a judge question in shadow; `agentswarm new` writes a seed that passes them. docs/design/phase-9-conventions.md | The full software project, or held-out tests passing on poor code |
| A failure lowers the next model's expected success | After a failed attempt the next fails 74-81% of the time, against 33% in general (docs/design/error-correlation.md); the cascade overrates cheap options after a failure. Counts small and confounded | A run with routing acting has 30 or more failed steps followed by another model |
| Check acceptance tests themselves (with Jev) | A Jev check in shadow, measured on the accept probes (routing-per-role.md, step 6) | A wrong acceptance test seen in a run |
| Prove the active gate's false-promotion rate | 1/41 false promotions pooled, 0/16 held out; the 95% bound reaches 5% only at about 73 known promotions without error | Before relying on the active gate unattended |
| Explicit revert of a merged artifact (§9) | `resolve --drop` retires an artifact but its merged code stays; reverting is an explicit, logged action for a person or the supervisor | Dropping merged work is needed |

### Safety and hygiene (from the audits)

| Item | What and why | Trigger |
| --- | --- | --- |
| A02, rest: in-process tampering | Tests are counted in a guarded copy, but the product's code runs in the test process and could patch pytest from inside; closing it means running the tests apart from the product | Unattended runs (goal 13, the week-long swarm), or any sign of tampering |
| A03/A06, rest: concurrent admission | Nothing is reserved while a call runs, so calls at the same time can each be admitted against the same headroom; Jev's calls are metered but not admitted | Several runs at once, or an overshoot seen in the ledger |
| A05: idempotent routing outcomes | An outcome written before its board marker is counted twice after a crash, quietly skewing the router; a unique key in the ledger | Unattended runs that rely on routing (goal 17's overnight runs) |
| CI, and the rest of the audits' hygiene | CI first (cheap; pushing it is the user's), with slow tests marked; then checks off the event loop, git timeouts and conflict refresh, disk bounds, fencing for several owners, event schema versions, indexed board queries, run manifests, refactors of cli.py and executor.py | CI when the user wants it; the rest when a run needs it |

## Settled

The user's ideas that were decided, one line each (the reasons are in git history and the design docs).

- Reject "too good" solutions to avoid overspending: dropped; overspending is handled where the model is chosen.
- Step down to a cheaper model now and then: covered by Thompson sampling.
- Discount old outcomes, like an EMA: built (discounted Thompson sampling).
- Scenario play, a team playing a user: dropped; reconsider if drafted specs miss what users need.
- Tune which model to use when, from the swarm's own data: adopted (the routing ledger).
- Minimise cost subject to a good enough product: adopted as goal 4.
- Decomposition as interpolation instead of extrapolation: adopted (RESEARCH.md section 5).
- Qwen's size ladder as the model axis: adopted for the competitiveness study, and now goal 17's benchmark.
- More compute than 24 GB, a bigger local machine, all OpenRouter models chosen automatically: folded into goal 17 (the benchmark decides which machine).
- Post-mortems: replay of solved steps is goal 17's benchmark; the waste report was dropped (2026-11-29).
- Control outside the model call (typed tool requests): built and measured, lost to the tool loop, not the default.
- Tools as a first-class part of the framework: ongoing by measured waste; no MCP (2026-10-08).
- Research overviews and blog posts for atle.dev: built (the document pipeline and the studio).
- Internet research: built as goal 14 (Tavily, iterative search).
- One command from topic to published document, with the user's approvals: built (the pipeline and the studio).
- Red teams from several perspectives: built for documents; for code, part of the audit type.
- The red team checks factual findings against the sources: done 2026-11-25.
- Livelier reading: numbered citations built; nothing else asked.
- A self-supervised project: built (TOML, YAML, JSONPath with every test hidden).
- Outside audit A01, A02 (guarded test copy), A03/A06 (admission at every call), A04: done; the rest is open above.
