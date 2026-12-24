import asyncio
from pathlib import Path

import pytest

from agentswarm.control.stand_in import (
    Calculator,
    EvidenceToolbox,
    NotForTheStandIn,
    Pause,
    PauseChoice,
    StandIn,
    StandInReply,
)
from agentswarm.llm.workers import CutOff, FakeWorker, Toolbox


def pause(delegable: bool = True, items: tuple[str, ...] = (), text: str | None = None) -> Pause:
    return Pause(
        title="Approve publishing",
        details="The red team's findings, to fix unless you untick them.",
        choices=(PauseChoice(name="yes", meaning="finish"), PauseChoice(name="revise", meaning="fix")),
        items=items,
        text=text,
        criteria=("Untick a finding the document shows to be wrong.",),
        evidence=("document.md",),
        delegable=delegable,
    )


def reply(choice: str = "yes", untick: tuple[int, ...] = (), text: tuple[str, ...] = ()) -> StandInReply:
    return StandInReply(
        checks=("document.md: the weights are (0.25, 0.25, 0.50)",),
        choice=choice,
        untick=untick,
        text=text,
        reasons="The finding is wrong.",
    )


class TestCalculator:
    def test_it_does_the_arithmetic_a_reader_checks_numbers_with(self) -> None:
        softmax = Calculator.evaluate("exp(1.41) / (2*exp(0.71) + exp(1.41))")
        assert round(softmax, 3) == 0.502
        assert Calculator.evaluate("round(2/3, 2)") == 0.67 and Calculator.evaluate("-2**2 + max(1, 5)") == 1

    def test_anything_but_arithmetic_is_refused(self) -> None:
        for expression in ("__import__('os')", "open('x')", "(1).real", "x + 1", "2 ** 100000"):
            with pytest.raises(ValueError):
                Calculator.evaluate(expression)


class TestEvidenceToolbox:
    def test_it_reads_and_searches_the_folder_and_nothing_outside_it(self, tmp_path: Path) -> None:
        (tmp_path / "sources").mkdir()
        (tmp_path / "sources" / "paper.txt").write_text("decoder time fell from 46 to 3.8 microseconds\n")
        (tmp_path.parent / "secret.txt").write_text("key")
        tools = EvidenceToolbox(tmp_path)
        assert tools.list_files() == "sources/paper.txt"
        assert (
            tools.search("3\\.8 micro")
            == "sources/paper.txt:1: decoder time fell from 46 to 3.8 microseconds"
        )
        assert tools.read_file("../secret.txt").startswith("error:")
        assert tools.calculate("exp(").startswith("error:")

    def test_it_skips_the_history_and_files_that_are_not_documents(self, tmp_path: Path) -> None:
        (tmp_path / "history" / "m1").mkdir(parents=True)
        (tmp_path / "history" / "m1" / "document.md").write_text("an earlier version")
        (tmp_path / "board").mkdir()
        (tmp_path / "board" / "blackboard.sqlite").write_bytes(b"SQLite format 3\x00")
        (tmp_path / "document.md").write_text("the version now")
        tools = EvidenceToolbox(tmp_path)
        assert tools.list_files() == "document.md"
        assert tools.search("version") == "document.md:1: the version now"
        assert tools.read_file("board/blackboard.sqlite").startswith("error:")
        assert tools.read_file("history/m1/document.md").startswith("error:")


class TestStandIn:
    def test_a_pause_not_handed_over_is_never_answered(self, tmp_path: Path) -> None:
        worker = FakeWorker([])
        with pytest.raises(NotForTheStandIn, match="for a person"):
            asyncio.run(StandIn(worker).answer("a goal", pause(delegable=False), tmp_path))
        assert worker.calls == []  # no model was asked

    def test_it_answers_with_its_checks_and_reasons_having_had_the_tools(self, tmp_path: Path) -> None:
        def step(toolbox: Toolbox | None) -> StandInReply:
            assert isinstance(toolbox, EvidenceToolbox)
            return reply(choice="yes", untick=(1,))

        answered = asyncio.run(StandIn(FakeWorker([step])).answer("a goal", pause(items=("a",)), tmp_path))
        assert answered.choice == "yes" and answered.untick == (1,) and answered.checks

    def test_an_answer_that_breaks_off_is_asked_for_once_more(self, tmp_path: Path) -> None:
        def broken(_: Toolbox | None) -> StandInReply:
            raise CutOff("Unterminated string")

        worker = FakeWorker([broken, lambda _: reply()])
        assert asyncio.run(StandIn(worker).answer("g", pause(), tmp_path)).choice == "yes"
        with pytest.raises(CutOff):
            asyncio.run(StandIn(FakeWorker([broken, broken])).answer("g", pause(), tmp_path))

    def test_a_reply_says_what_text_it_adds_even_when_none(self) -> None:
        with pytest.raises(ValueError, match="text"):  # left out, its instructions were lost in the reasons
            StandInReply.model_validate({"checks": ["a"], "choice": "revise", "reasons": "Fix section 2."})

    def test_a_reply_that_doesnt_fit_the_pause_is_refused(self, tmp_path: Path) -> None:
        for wrong, why in (
            (reply(choice="publish"), "not one of yes, revise"),
            (reply(untick=(2,)), "unticked item 2"),
            (reply(text=("say more",)), "takes none"),
        ):
            with pytest.raises(NotForTheStandIn, match=why):
                asyncio.run(
                    StandIn(FakeWorker([lambda _, r=wrong: r])).answer("g", pause(items=("a",)), tmp_path)
                )


class UpperCase:
    """Converts a document by upper-casing it: shows the toolbox used the converter."""

    def read(self, path: Path) -> str:
        return path.read_text().upper()


class TestConvertedSources:
    def test_a_pdf_is_read_through_the_converter_and_plain_files_as_they_are(self, tmp_path: Path) -> None:
        (tmp_path / "paper.pdf").write_text("a paper on data")
        (tmp_path / "papers.md").write_text("the list")
        tools = EvidenceToolbox(tmp_path, UpperCase())
        assert tools.read_file("paper.pdf") == "A PAPER ON DATA"
        assert tools.read_file("papers.md") == "the list"
        assert tools.search("PAPER ON") == "paper.pdf:1: A PAPER ON DATA"

    def test_a_converted_source_is_cut_to_its_opening(self, tmp_path: Path) -> None:
        (tmp_path / "long.pdf").write_text("x" * (EvidenceToolbox.SOURCE_LIMIT + 50))
        assert (
            len(EvidenceToolbox(tmp_path, UpperCase()).read_file("long.pdf")) == EvidenceToolbox.SOURCE_LIMIT
        )
