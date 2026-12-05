# Tutorials from a git repository: design (started 2026-12-05)

## The goal

The user (2026-12-04/05): a project that turns a git repository into a README or tutorial, ahead of the open-coder benchmark ("This should go first"). It serves goal 1 (a third kind of product, between software and documents), goal 12 (hardening toward a goal: unlike an essay, a tutorial can fail objectively) and goal 13 (started and approved in the studio). The backlog's full software project waits on "the codebase documentation working"; this is that piece.

**Who it is for:** a developer new to the repository who wants to install it, run it and make a first change. **First targets:** a small repository the swarm built (one of the parsers), then AgentSwarm itself, whose README also matters to the user's job applications.

## What the evidence says

| Finding | Source | Consequence |
| --- | --- | --- |
| Repository documentation generated in dependency order by several agents (reader, searcher, writer, verifier) beats a single call; it is scored on completeness, helpfulness and truthfulness, by deterministic checks and an LLM judge | [DocAgent, 2025](https://arxiv.org/abs/2504.08725) | Ground every statement in the code; the judge is a weaker measure than a check that runs |
| Repository-level documentation kept current by regenerating what a git change touches | [RepoAgent, 2024](https://arxiv.org/abs/2402.16667) | Fits goal 16 later: a commit is an event, and only the sections citing changed files are redone |
| Whole-repository documentation benchmarked with hierarchical rubrics and LLM judges | [CodeWiki, 2025](https://arxiv.org/abs/2510.24428) | The field's measures are judges and rubrics; none we found executes the documentation's examples |
| Questions answered from a text alone measure what the text conveys | QAGS, QuestEval (documents.md) | Hidden questions about the repository, answered from the tutorial alone |

The gap is the opportunity: a tutorial's commands and code can be **run**, so part of its quality is a demonstrated pass or fail, not an opinion (the red team as the user means it: demonstrate the failure).

## The measures (the definition of done)

1. **It runs.** Every fenced shell and code block, in order, in a fresh clone of the repository at the pinned commit, in the Docker sandbox, with no network keys. A block either passes (exit 0, and the stated output if the tutorial states one) or it is a finding with its error. Blocks that need something the sandbox can't have (an API key, a GPU) must say so in the text and are skipped, counted apart. Plain code, no model calls.
2. **It is grounded.** Every statement about the code cites a file (and lines); the existing claim checker verifies each against the cited file, as the citation audit does for papers.
3. **It teaches (held out).** Questions a newcomer would ask, written by a separate questioner from the code and never shown to the writer, answered by a reader model from the tutorial alone and graded against the questioner's answers (evaluation/questions.py, as for documents). Later, if questions prove too soft: held-out tasks derived from the repository's own tests, which a reader agent must complete from the tutorial and the sandbox alone.

**Baseline at equal cost (RESEARCH.md P8):** one strong model call with the repo map and the key files, writing the whole README, scored by the same three measures. The repository's own README is scored too, as a reference point.

## The build, in order

1. **The sample runner** (free): extracts the blocks from a Markdown file and runs them in the sandbox on a clean clone; a report per block. First used on existing READMEs (AgentSwarm's, the parsers'), which is evidence before any model call: how often hand-written READMEs fail to run.
2. **The repository as sources:** a snapshot of the tracked text files at a commit, plus the repo map, in run.sources; the request names a repository and commit instead of a topic search.
3. **Findings into the review loop:** a failing block becomes a finding for the section that holds it (no referee needed: the failure is demonstrated), and revisions are accepted only if the block count passing does not fall (the ratchet).
4. **The questioner and the exam** for measure 3.
5. **The studio:** a repository path as the start of a document run, with the same approvals (goal 13).
6. **First paid run** on the small repository, the swarm against the baseline; each paid run with its one-line plan and the user's yes.

## Decisions made during implementation

- **One shell for the whole tutorial (2026-12-05).** Each sandbox command runs in a fresh container, but a tutorial's blocks depend on each other (an install, a `cd`, a variable). The blocks become one bash script with `set -eE` and an ERR trap: state carries over, the first failing command of a block ends the run, and markers in the output give each block its outcome. Stopping at the first failure was chosen over carrying on: later blocks usually depend on the failed one, and their failures would repeat it. Python blocks run cumulatively (each after the ones before), as a reader's session would.
- **The reader's own steps are skipped (2026-12-05).** The check starts in a clean copy of the repository (`git archive` at the pinned commit), so a `git clone` line and a `cd` into the repository's directory are skipped rather than failed.
- **Its own image, with the network and without keys (2026-12-05):** docker/sandbox-tutorial.Dockerfile adds uv, git and curl to the Python image, since tutorials install things; uv's cache lives in the mounted copy because the root filesystem is read-only.
- **First evidence (2026-12-05, free):** AgentSwarm's own README, run by `agentswarm check-tutorial .`: 3 of 16 runnable blocks passed (install, a first run with the fake executor, the git log); block 4 is `ollama pull`, which the sandbox can't do and the README doesn't mark, so the 12 blocks after it were not reached. The check does what it should: a hand-written README's first unmarked dependency stops it, and a writer must either mark such blocks or order the tutorial so that what runs without a local model comes first.
- **The repository as sources (2026-12-05, step 2):** `agentswarm write TOPIC --repository DIR [--commit REF]` makes the repository's files at that commit the run's sources (evaluation/repository.py), read through git without a checkout, so the user's repository is never changed (workspace/git.py `Commit`, which also replaced the tutorial check's own call to git: git.py is the only place that runs it). Each text file is one source with its lines numbered, so a statement can cite file and lines for measure 2; the repository map (RepoMap, now over any tree of files) is one more source; the commit and the files taken and left out are recorded in `.repository.json` beside them, for the tutorial check. Left out: lock files, binaries, empty files and text over 100 kB. A source is named file first (`parser.py in tomlparse`) because the import keeps 30 characters of a name. The repository's own README is a source like any file: a developer writing a tutorial reads it too; the comparison with it (measure 1-3) is unaffected, since it is scored apart. First look, free: the swarm's TOML parser at its final commit gives 34 sources (its 5 package files, 27 acceptance test files, the TOML spec in 2 parts, the map). Not yet done: the brief and the writers' prompts still speak of papers; a tutorial's brief comes with the studio start (step 5), or earlier if the first run shows it matters.
