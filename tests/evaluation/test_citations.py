from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel

from agentswarm.evaluation.citations import (
    Audited,
    AuditRecord,
    Change,
    CitationAnswer,
    CitationAudit,
    CitationRequest,
    Elsewhere,
    Side,
    Support,
)
from agentswarm.llm.workers import FakeWorker, Toolbox


def ruling(support: Support, page_right: bool | None = None):
    def step(toolbox: Toolbox | None) -> BaseModel:
        return CitationAnswer(reason="the source says so", support=support, page_right=page_right)

    return step


def level(tmp_path: Path) -> Path:
    for sub in ("sections", "sources"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    (tmp_path / "sources" / "rep-p001.md").write_text(
        "# Rep, pages 1-3\n\n[page 1]\nIntro.\n\n[page 2]\nThe loss is L1.\n\n[page 3]\nResults.\n"
    )
    (tmp_path / "sections" / "01-a.md").write_text(
        "## A\n\nThe loss is L1 [@rep-p001, page 2].\nAn uncited line.\nIt beats all [@rep-p001].\n"
    )
    return tmp_path


class TestCitationAudit:
    def test_cited_lines_are_sampled_and_a_named_page_is_given_with_its_neighbours(
        self, tmp_path: Path
    ) -> None:
        audit = CitationAudit(level(tmp_path), FakeWorker([]))
        assert [s for _, s in audit.statements()] == [
            "The loss is L1 [@rep-p001, page 2].",
            "It beats all [@rep-p001].",
        ]
        source = audit.sources("The loss is L1 [@rep-p001, page 2].")[0]
        assert source.page == 2 and "[page 1]" in source.text and "[page 3]" in source.text

    async def test_each_statement_ruled_and_counted(self, tmp_path: Path) -> None:
        worker = FakeWorker([ruling(Support.SUPPORTED, True), ruling(Support.PARTLY)])
        audit = CitationAudit(level(tmp_path), worker)
        results = await audit.audit(audit.statements())
        assert isinstance(worker.calls[0][1], CitationRequest)
        text = CitationAudit.render(results)
        assert text.startswith("2 statements: 1 supported, 1 partly, 0 unsupported, 0 not ruled")
        assert "named page right 1 of 1" in text


class TestElsewhere:
    SOURCES: ClassVar[dict[str, str]] = {
        "act-10": "# Act, part 10 of 24\n\n'Intended purpose' means the use the provider intends.",
        "act-11": "# Act, part 11 of 24\n\nA provider follows the intended purpose.",
        "act-2-10": "# Another act, part 10\n\nThe intended purpose of another act.",
        "rep-p001": "[page 1]\nThe provider intends a use.",
    }

    def test_a_statement_is_given_the_passages_of_the_same_document_that_share_its_words(self) -> None:
        found = Elsewhere.passages(
            "Intended purpose is the use the provider intends [@act-11].", self.SOURCES
        )
        assert [f.name for f in found] == ["act-10"] and "means the use" in found[0].text

    def test_a_named_page_or_a_source_in_one_part_has_nothing_elsewhere(self) -> None:
        sources = {**self.SOURCES, "rep-p009": "[page 9]\nThe provider intends a use.", "note": "A use."}
        assert Elsewhere.passages("The provider intends a use [@rep-p001, page 1].", sources) == ()
        assert Elsewhere.passages("The provider intends a use [@note].", sources) == ()

    async def test_the_audit_gives_them_to_the_referee(self, tmp_path: Path) -> None:
        (tmp_path / "sections").mkdir()
        (tmp_path / "sources").mkdir()
        (tmp_path / "sections" / "01-a.md").write_text("The provider intends the use [@act-11].\n")
        for name, text in self.SOURCES.items():
            (tmp_path / "sources" / f"{name}.md").write_text(text)
        worker = FakeWorker([ruling(Support.SUPPORTED)])
        audit = CitationAudit(tmp_path, worker)
        await audit.audit(audit.statements())
        request = worker.calls[0][1]
        assert isinstance(request, CitationRequest) and [e.name for e in request.elsewhere] == ["act-10"]


class TestChange:
    KEPT = "The loss is L1 [@rep-p001, page 2]."
    OLD = "It beats all [@rep-p001]."
    NEW = "It beats most [@rep-p001]."

    async def test_only_the_changed_statements_are_ruled_on(self, tmp_path: Path) -> None:
        worker = FakeWorker([ruling(Support.SUPPORTED)])
        audit = CitationAudit(level(tmp_path), worker)
        section = tmp_path / "sections" / "01-a.md"
        section.write_text(section.read_text().replace(self.OLD, self.NEW))
        record = AuditRecord(
            statements=(self.KEPT, self.OLD),
            rulings={self.KEPT: Support.SUPPORTED, self.OLD: Support.UNSUPPORTED},
        )
        change, updated = await audit.change(record, 20, 1)
        assert len(worker.calls) == 1  # the kept and the replaced statement keep their rulings
        assert change.share(0.5) == 1.0 and change.error == 0.0
        assert updated.statements == (self.KEPT, self.NEW) and updated.rulings[self.NEW] is Support.SUPPORTED

    async def test_an_unchanged_document_keeps_its_share_at_no_cost(self, tmp_path: Path) -> None:
        worker = FakeWorker([])
        change, _ = await CitationAudit(level(tmp_path), worker).change(
            AuditRecord(statements=(self.KEPT, self.OLD)), 20, 1
        )
        assert change.share(0.8) == 0.8 and not worker.calls

    async def test_replaced_statements_never_ruled_on_are_ruled_on_from_the_record(
        self, tmp_path: Path
    ) -> None:
        worker = FakeWorker([ruling(Support.PARTLY)])
        record = AuditRecord(statements=(self.KEPT, self.OLD, "A removed line [@rep-p001]."))
        change, _ = await CitationAudit(level(tmp_path), worker).change(record, 20, 1)
        assert (change.added.size, change.replaced.size) == (0, 1)
        assert change.replaced.count(Support.PARTLY) == 1

    def test_a_sampled_change_has_an_error_and_an_unruled_side_moves_nothing(self) -> None:
        half = Side(size=80, rulings=(Support.SUPPORTED,) * 10 + (Support.PARTLY,) * 10)
        assert 0.05 < Change(before=150, after=150, added=half, replaced=half).error < 0.09
        unknown = Side(size=1, rulings=(None,))
        none = Side(size=0, rulings=())
        assert Change(before=10, after=11, added=unknown, replaced=none).share(0.8) == 0.8

    def test_what_new_statements_lack_is_never_cancelled_by_those_they_replaced(self) -> None:
        added = Side(size=60, rulings=(Support.SUPPORTED,) * 18 + (Support.PARTLY,) * 2)
        replaced = Side(size=43, rulings=(Support.SUPPORTED,) * 15 + (Support.PARTLY,) * 5)
        share = Change(before=208, after=225, added=added, replaced=replaced).share(0.99)
        assert share == pytest.approx(1 - 6 / 225)  # not 100%

    def test_the_record_is_kept_in_the_folder(self, tmp_path: Path) -> None:
        assert AuditRecord.load(tmp_path) is None
        record = AuditRecord(statements=(self.KEPT,), rulings={self.KEPT: Support.PARTLY})
        record.save(tmp_path)
        assert AuditRecord.load(tmp_path) == record

    def test_a_versions_statements_short_of_support_are_named_with_the_reason(self) -> None:
        results = [
            Audited(file="a", statement=s, support=ruled, page_right=None, reason=f"about {s}")
            for s, ruled in ((self.KEPT, Support.SUPPORTED), (self.OLD, Support.PARTLY))
        ]
        record = AuditRecord().after((self.KEPT, self.OLD), results)
        assert record.lacking() == ((self.OLD, Support.PARTLY, f"about {self.OLD}"),)
        assert record.after((self.KEPT, self.NEW), []).lacking() == ()  # gone from the next version
