"""The decisions a document run makes without asking, in one file (pipeline/policy.yaml): what Claude decided
by hand during a chat before (the user, 2026-10-19: "I'm a bit uncomfortable that you make all the decisions
about what to run"). Changing a decision is editing a number; each run records the policy it used."""

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field

from agentswarm.core.config import RetrievalConfig
from agentswarm.pipeline.run import RunRequest


class Estimates(BaseModel):
    """Expected costs, from the runs of 2026-10-18/19, to plan a run and to stop before a stage that wouldn't
    fit the budget (estimates, not limits)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: float = 0.03  # the questions, planned on the planner model before the search
    find: float = 0.06  # the picker on the planner model, 40 candidates (0.04-0.05 measured)
    write_per_1000_words: float = 0.05  # 0.19-0.29 for 6,000-9,000 words
    audit: float = 0.15  # 20 statements on the referee (2026-11-10: $0.16)
    review_per_section: float = 0.07  # one claims round: the sleep tutorial, $0.97 for 8 sections x 2 rounds
    # a search the changes need, up to three of them: a guess from the searches at the sources pause ($0.3-0.6
    # with the threads checked, which this one leaves out), to be measured on the first runs that make one
    gather: float = 0.30
    attack: float = 0.05  # the red team on the finished document (2026-11-23: about $0.04)

    def write(self, words: int) -> float:
        return self.write_per_1000_words * words / 1000

    def review(self, sections: int) -> float:
        return self.review_per_section * sections


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    papers: int = Field(default=5, gt=0)  # sources the finder picks
    words: int = Field(default=3000, gt=0)  # the document's length cap, unless the run says otherwise
    review_threshold: float = Field(default=0.9, gt=0, le=1)  # fully supported citations wanted
    # The review's rounds (every cited statement checked, ruled on and fixed), in one review after the first
    # audit; 0: no review. Two (the user, 2026-11-10): the second fixes what the first's revisions missed
    review_rounds: int = Field(default=2, ge=0)
    audit_sample: int = Field(default=20, gt=0)
    audit_seed: int = 1
    estimates: Estimates = Estimates()
    goal: str  # the brief's template: {topic} and {reader}
    tutorial_goal: str  # the same for a tutorial from a repository (docs/design/repo-tutorial.md)
    # writers on passages (docs/design/rag.md step 4): each section's passages of its sources, not the sources
    # whole; None: whole. Set only by the comparison's policy file, which decides the default (due 2026-12-04)
    passages: RetrievalConfig | None = None

    DEFAULT: ClassVar[Path] = Path(__file__).with_name("policy.yaml")

    @classmethod
    def load(cls, path: Path | None = None) -> Self:
        return cls.model_validate(yaml.safe_load((path or cls.DEFAULT).read_text()))

    def brief(self, request: RunRequest, questions: Sequence[str] = ()) -> str:
        """The writers' brief: the user's own goal or the template (a tutorial's, for a run from a
        repository), with the questions the user approved."""
        template = self.goal if request.repository is None else self.tutorial_goal
        brief = request.goal or template.format(topic=request.topic, reader=request.reader)
        if not questions:
            return brief
        listed = "\n".join(f"- {q}" for q in questions)
        return f"{brief}\n\nThe document must answer these questions, which the user approved:\n{listed}"

    def plan(self, words: int, sections: int = 10) -> str:
        """The run's expected costs, step by step, for the user before it starts."""
        e = self.estimates
        review = self.review_rounds * e.review(sections) + e.audit
        return (
            f"questions ${e.scope:.2f}, sources ${e.find:.2f}, writing ${e.write(words):.2f}, "
            f"citation audit ${e.audit:.2f}; "
            f"a review of {self.review_rounds} rounds ${review:.2f} (for the reader; citations too if fewer "
            f"than {self.review_threshold:.0%} hold up); the red team's last look ${e.attack:.2f}"
        )

    def expected(self, words: int, sections: int = 10) -> float:
        """The whole run's expected cost: sources, writing, an audit, and the review's rounds with the audit
        after them."""
        e = self.estimates
        review = self.review_rounds * e.review(sections) + e.audit if self.review_rounds else 0.0
        return e.scope + e.find + e.write(words) + e.audit + review + e.attack
