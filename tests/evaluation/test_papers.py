import json
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel

from agentswarm.evaluation.documents import DocumentImport
from agentswarm.evaluation.papers import (
    ArxivSearch,
    Candidate,
    Coverage,
    CoverageRequest,
    Found,
    Holes,
    OpenAlexSearch,
    OpenAlexWork,
    Originals,
    PageMetadata,
    PaperFinder,
    PickedPaper,
    PickRequest,
    QueryRequest,
    ReadingFolder,
    ReadingList,
    SearchQueries,
    SearchRound,
    Standing,
    TavilySearch,
    ThreadAnswer,
    ThreadExcerpt,
    WebPage,
    WiderTitles,
    WideSearch,
    WikipediaSearch,
)
from agentswarm.llm.workers import Toolbox
from tests.support.fakes import ScriptedWorker

FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2305.20050v1</id>
    <published>2023-05-31T17:59:00Z</published>
    <title>Let's Verify
      Step by Step</title>
    <summary>  Process supervision beats outcome supervision.  </summary>
    <author><name>Hunter Lightman</name></author>
    <author><name>Vineet Kosaraju</name></author>
  </entry>
</feed>
"""


def paper(id: str, title: str = "A paper") -> Candidate:
    return Candidate(id=id, title=title, authors=("A. Author",), year=2024, abstract="About it.")


class FakeSearch:
    def __init__(
        self,
        results: dict[str, list[Candidate]],
        titles: dict[str, Candidate] | None = None,
        ignore_limit: bool = False,
    ) -> None:
        self.refuse: set[str] = {"broken"}
        self._results = results
        self._ignore_limit = ignore_limit
        self._titles = titles or {}
        self.downloaded: list[str] = []

    def search(self, query: str, limit: int) -> list[Candidate]:
        return self._results.get(query, [])[: None if self._ignore_limit else limit]

    def titled(self, title: str) -> Candidate | None:
        return self._titles.get(title)

    def download(self, paper: Candidate, path: Path) -> None:
        if paper.id in self.refuse:
            raise OSError("no such PDF")
        self.downloaded.append(paper.id)
        path.write_bytes(b"%PDF")

    def described(self, paper: Candidate) -> Candidate:
        return paper


class FakeReader:
    """A downloaded source's text: the file as written."""

    def read(self, path: Path) -> str:
        return path.read_text(errors="replace")


def finder(picked: list[str], search: FakeSearch) -> tuple[PaperFinder, list[PickRequest]]:
    asked: list[PickRequest] = []

    def pick(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
        assert isinstance(payload, PickRequest)
        asked.append(payload)
        return ReadingList(papers=[PickedPaper(id=p, why=f"{p} adds this") for p in picked])

    worker = ScriptedWorker(
        {
            SearchQueries: lambda payload, toolbox: SearchQueries(
                queries=["verifiers", "search"], known=["Let's Verify Step by Step", "Invented"]
            ),
            ReadingList: pick,
        }
    )
    return PaperFinder(worker, search, reader=FakeReader()), asked


class TestArxivSearch:
    def test_a_garbled_author_list_is_cleaned(self) -> None:
        # arXiv's own record of GLM-4.5 (2508.06471)
        names = ("GLM-4. 5 Team", " :", "Aohan Zeng")
        assert [ArxivSearch.author(n) for n in names] == ["GLM-4.5 Team", "", "Aohan Zeng"]

    def test_a_person_split_in_two_is_one_author_again(self) -> None:
        # arXiv's record of V-JEPA 2 (2506.09985); a one-word team name or an initial stays apart
        names = ["Russell Howes", "Mojtaba", "Komeili", "Matthew Muckley", "DeepSeek-AI"]
        assert ArxivSearch.joined(names) == (
            "Russell Howes",
            "Mojtaba Komeili",
            "Matthew Muckley",
            "DeepSeek-AI",
        )

    def test_an_atom_entry_becomes_a_candidate_without_its_version(self) -> None:
        [found] = ArxivSearch.parse(FEED)
        assert found.id == "2305.20050" and found.year == 2023
        assert found.title == "Let's Verify Step by Step"
        assert found.authors == ("Hunter Lightman", "Vineet Kosaraju")
        assert found.abstract == "Process supervision beats outcome supervision."
        assert found.venue == "arXiv preprint 2305.20050" and found.pdfs == (
            "https://arxiv.org/pdf/2305.20050",
        )


WORKS = b"""{"results": [
  {"id": "https://openalex.org/W2086162146", "title": "Sleep-dependent memory consolidation",
   "publication_year": 2005, "authorships": [{"author": {"display_name": "Matthew P. Walker"}}],
   "abstract_inverted_index": {"Sleep": [0], "consolidates": [1], "memory": [2]},
   "best_oa_location": {"pdf_url": "https://www.nature.com/articles/nature04286.pdf", "source": null},
   "primary_location": {"source": {"display_name": "Nature"}}, "cited_by_count": 1849,
   "open_access": {"oa_status": "green", "oa_url": "https://www.ncbi.nlm.nih.gov/pmc/articles/1"}},
  {"id": "https://openalex.org/W1", "title": "No open PDF", "publication_year": 2001, "authorships": [],
   "best_oa_location": {"pdf_url": null}, "primary_location": null}
]}"""


class TestOpenAlexSearch:
    def test_works_become_candidates_with_their_links(self) -> None:
        found, without = OpenAlexSearch.parse(WORKS)
        assert without.pdfs == ()  # still a candidate: a person may fetch it
        assert found.free == "https://www.ncbi.nlm.nih.gov/pmc/articles/1" and found.access == "green"
        assert found.id == "W2086162146" and found.year == 2005 and found.cited == 1849
        assert found.abstract == "Sleep consolidates memory" and found.venue == "Nature"
        assert found.reference("w2086162146").short == "Walker, 2005"

    def test_a_title_is_known_by_the_record_that_names_people_and_a_cut_one_by_its_only_work(self) -> None:
        def work(id: str, title: str, *people: str, year: int = 1996) -> Candidate:
            return paper(id, title).model_copy(update={"authors": people, "year": year})

        class Index(OpenAlexSearch):
            def works(self, filter: str, limit: int) -> list[Candidate]:
                return [
                    work("W1", "Accuracy and Stability"),
                    work("W2", "Accuracy and stability of numerical algorithms"),
                    work("W7", "Accuracy and Stability of Numerical Algorithms", "A Reviewer", year=1999),
                    work("W3", "Accuracy and Stability of Numerical Algorithms", "N. J. Higham"),
                    work("W4", "The Uneven Impact of AI on Work: Kenya", "N. Otis"),
                    work("W5", "The Road to a Proof of It: One", "A"),
                    work("W6", "The Road to a Proof of It: Two", "B"),
                ]

        def id(title: str) -> str | None:
            found = Index().catalogued(title)
            return found.id if found is not None else None

        assert id("Accuracy and stability of numerical algorithms") == "W3"
        assert id("The Uneven Impact of AI on ...") == "W4"
        assert id("The Uneven ...") is None  # too short to know a work by
        assert id("The Road to a Proof ...") is None  # two works begin so
        assert id("The Uneven Impact of AI on") is None  # not cut: another title

    def test_the_key_goes_to_the_index_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(OpenAlexSearch.KEY, "test-key")
        index = OpenAlexSearch()
        assert index.headers(index.API + "?filter=x")["Authorization"] == "Bearer test-key"
        assert "Authorization" not in index.headers("https://example.org/paper.pdf")
        monkeypatch.delenv(OpenAlexSearch.KEY)
        assert "Authorization" not in index.headers(index.API + "?filter=x")

    def test_repository_links_come_before_the_journals(self) -> None:
        work = OpenAlexWork.model_validate(
            {
                "id": "https://openalex.org/W9",
                "best_oa_location": {"pdf_url": "https://journal/a.pdf", "source": {"type": "journal"}},
                "locations": [
                    {"pdf_url": "https://journal/a.pdf", "source": {"type": "journal"}},
                    {"pdf_url": "https://pmc/a.pdf", "source": {"type": "repository"}},
                    {"pdf_url": None},
                ],
            }
        )
        assert OpenAlexSearch.links(work) == ("https://pmc/a.pdf", "https://journal/a.pdf")

    def test_a_page_that_is_not_a_pdf_is_refused(self, tmp_path: Path) -> None:
        class Landing(OpenAlexSearch):
            def fetch(self, url: str) -> bytes:
                return b"<html>Please verify you are human</html>"

        with pytest.raises(OSError):
            Landing().download(
                paper("W1").model_copy(update={"pdfs": ("https://x/p.pdf",)}), tmp_path / "W1.pdf"
            )
        assert not (tmp_path / "W1.pdf").exists()


class TestCandidate:
    def test_the_reference_comes_from_the_record(self) -> None:
        r1 = Candidate(
            id="2501.12948",
            title="DeepSeek-R1",
            authors=("DeepSeek-AI", "Daya Guo", *(f"A{n} B{n}" for n in range(10))),
            year=2025,
            abstract="",
            venue="arXiv preprint 2501.12948",
        )
        reference = r1.reference("2501-12948")
        assert reference.year == "2025" and reference.short == "DeepSeek-AI et al., 2025"
        assert reference.authors.startswith("DeepSeek-AI, Guo, D., B0, A.") and reference.authors.endswith(
            "et al."
        )
        assert reference.venue == "arXiv preprint 2501.12948"
        two = Candidate(id="1", title="T", authors=("Ann Lee", "Bo Kim"), year=2020, abstract="")
        assert two.reference("1").short == "Lee and Kim, 2020"
        stray = Candidate(id="2", title="T", authors=("Steffen Gais", "Jan Born A"), year=2004, abstract="")
        assert stray.reference("2").short == "Gais and Born, 2004"  # OpenAlex's "Jan Born A"
        assert stray.reference("2").authors == "Gais, S., Born, J."

    def test_a_bodys_name_is_whole_never_initials(self) -> None:
        nist = Candidate(
            id="W1",
            title="Generative Artificial Intelligence Profile",
            authors=("National Institute of Standards and Technology (U.S.)",),
            year=2024,
            abstract="",
        )
        reference = nist.reference("nist")
        assert reference.authors == "National Institute of Standards and Technology"
        assert reference.short == "National Institute of Standards and Technology, 2024"
        assert nist.download_name.startswith("national-institute-of-standards-and-technology-2024")
        assert Candidate.initialled("European Commission") == "European Commission"
        assert Candidate.surname("GLM-4.5 Team") == "GLM-4.5 Team"
        two = nist.model_copy(update={"authors": ("Ann Lee and Bo Kim",)})
        assert two.reference("two").authors == "Lee, A., Kim, B."
        twice = nist.model_copy(
            update={"authors": ("Thinking Machines Lab", "Bo Kim", "Thinking Machines Lab")}
        )
        assert twice.reference("twice").authors == "Thinking Machines Lab, Kim, B."

    def test_a_list_with_the_surnames_first_is_turned_round(self) -> None:
        def cited(author: str) -> str:
            page = Candidate(id="web:x", title="T", authors=(author,), year=2017, abstract="", site="x.org")
            return page.reference("x").authors

        assert cited("Chen, Danjue & Ahn, Soyoung & Noyce, David A.") == "Chen, D., Ahn, S., Noyce, D. A."
        assert cited("Lee, Ann; Kim, Bo") == "Lee, A., Kim, B."
        assert cited("Ann Lee & Bo Kim") == "Lee, A., Kim, B."
        assert Candidate.turned("Bogan, Ryan") == ["Bogan, Ryan"]
        assert Candidate.turned("Smith, Jones & Partners") == ["Smith, Jones & Partners"]

    def test_a_file_name_is_readable_plain_and_cut_at_a_word(self) -> None:
        replay = Candidate(
            id="W1",
            title="Replay and Time Compression of Recurring Spike Sequences in the Hippocampus",
            authors=("Zoltán Nádasdy",),
            year=1999,
            abstract="",
        )
        assert (
            replay.download_name
            == "nadasdy-1999-replay-and-time-compression-of-recurring-spike-sequences.pdf"
        )


class TestPaperFinder:
    async def test_candidates_from_every_query_are_pooled_once(self, tmp_path: Path) -> None:
        search = FakeSearch({"verifiers": [paper("1"), paper("2")], "search": [paper("2"), paper("3")]})
        found, asked = finder(["3", "1"], search)
        picked = await found.find("test-time compute", "ML", 5, tmp_path)
        assert [c.id for c in asked[0].candidates] == ["1", "2", "3"]
        assert [f.paper.id for f in picked.papers] == ["3", "1"]  # in the picker's order
        assert search.downloaded == ["3", "1"] and (tmp_path / paper("3").download_name).is_file()
        assert ReadingFolder.load(tmp_path) == picked

    async def test_known_titles_come_first_and_only_when_found(self, tmp_path: Path) -> None:
        verify = paper("2305.20050", "Let's Verify Step by Step")
        search = FakeSearch({"verifiers": [paper("1")]}, {"Let's Verify Step by Step": verify})
        found, asked = finder(["2305.20050"], search)
        await found.find("topic", "ML", 5, tmp_path)
        assert [c.id for c in asked[0].candidates] == ["2305.20050", "1"]

    async def test_the_candidates_are_capped_with_short_abstracts(self, tmp_path: Path) -> None:
        many = [paper(str(n)).model_copy(update={"abstract": "x" * 2000}) for n in range(60)]
        search = FakeSearch({"verifiers": many}, ignore_limit=True)  # arXiv's relevance pages, pooled
        found, asked = finder(["1"], search)
        await found.find("topic", "ML", 5, tmp_path)
        assert len(asked[0].candidates) == PaperFinder.CANDIDATES
        assert all(len(c.abstract) == PaperFinder.ABSTRACT for c in asked[0].candidates)

    async def test_a_paper_that_wont_download_is_still_picked_and_listed_for_the_user(
        self, tmp_path: Path
    ) -> None:
        gone = paper("W7", "Gone").model_copy(
            update={"pdfs": ("https://journal/x.pdf",), "page": "https://doi.org/1", "free": "https://pmc/1"}
        )
        search = FakeSearch({"verifiers": [gone, paper("1", "Here")]})
        search.refuse = {"W7"}
        found, asked = finder(["W7", "1"], search)
        picked = await found.find("topic", "ML", 5, tmp_path)
        assert (
            asked[0].candidates[0].pdfs == () and asked[0].candidates[0].page == ""
        )  # no links for the picker
        assert picked.papers[0].file is None and picked.papers[1].file == "author-2024-here.pdf"
        listing = (tmp_path / ReadingFolder.LISTING).read_text()
        assert "**Gone** (A. Author, 2024), W7: **not here yet**." in listing
        assert "- Gone: https://pmc/1, https://journal/x.pdf, https://doi.org/1" in listing
        (tmp_path / "x.full.pdf").write_text("x")  # fetched by hand, the publisher's name
        refreshed = picked.refreshed(
            [("x.full.pdf", "Journal 2024\nGone\nA. Author"), ("author-2024-here.pdf", "")]
        )
        assert [f.file for f in refreshed.papers] == ["x.full.pdf", "author-2024-here.pdf"]
        assert "not here yet" not in refreshed.render()

    async def test_invented_ids_and_repeats_are_dropped_and_the_count_kept(self, tmp_path: Path) -> None:
        search = FakeSearch({"verifiers": [paper("1"), paper("2"), paper("3")]})
        found, _ = finder(["9999.0001", "1v2", "1", "2", "3"], search)
        picked = await found.find("topic", "ML", 2, tmp_path)
        assert [f.paper.id for f in picked.papers] == ["1", "2"]

    def test_the_coverage_check_reads_a_page_without_its_navigation(self) -> None:
        page = (
            "Wide expert parallelism\n* [L](https://linkedin.com/share?u=x)\n[Technical Blog](https://n.com/blog)\n"
            "![](https://n.com/image.webp)\nDispatch sends each token to its experts' GPUs; see [DeepEP](https://x).\n"
        )
        assert PaperFinder.readable(page) == (
            "Wide expert parallelism Dispatch sends each token to its experts' GPUs; see [DeepEP](https://x)."
        )

    async def test_a_download_that_is_another_paper_is_not_kept(self, tmp_path: Path) -> None:
        asked = paper("1", "Humans and Automation: Use, Misuse, Disuse, Abuse").model_copy(
            update={"authors": ("Raja Parasuraman", "Victor Riley")}
        )
        filler = " ".join(f"word{n}" for n in range(60))

        class Serving(FakeSearch):
            text = ""

            def download(self, paper: Candidate, path: Path) -> None:
                path.write_text(self.text)

        search = Serving({"verifiers": [asked]})
        found, _ = finder(["1"], search)
        for text, kept in (
            (f"Why are decisions sometimes worse with support? Eugenio Alberdi {filler}", False),
            (f"HUMANS AND AUTOMATION: USE, MIS- USE, DISUSE, ABUSE {filler}", True),
            # slides that cite the paper, its title further in than a paper's own
            (f"Trusting Machines {filler} (Parasuraman and Riley, 1997) {filler * 8} {asked.title}", False),
            ("scanned", True),  # too little text to tell
        ):
            search.text = text
            listed = await found.download([Found(paper=asked, why="", file=None)], tmp_path)
            assert (listed[0].file is not None) is kept, text
            assert (tmp_path / asked.download_name).exists() is kept

    async def test_a_download_named_by_its_file_is_listed_under_its_texts_title(self, tmp_path: Path) -> None:
        class Texts(FakeSearch):
            def download(self, paper: Candidate, path: Path) -> None:
                path.write_text(f"{paper.title}\nhttps://x.gov/a_0.pdf\n\n# The Statement\n\nText.\n")

        found = paper("web:x", "a_0.pdf").model_copy(update={"kind": "txt"})
        find, _ = finder([], Texts({}))
        (kept,) = await find.download([Found(paper=found, why="", file=None)], tmp_path)
        assert kept.paper.title == "The Statement" and kept.file == found.download_name


class TestReadingFolder:
    def test_a_paper_removed_by_the_user_is_listed_as_removed_not_as_one_to_download(self) -> None:
        paper = Candidate(id="W1", title="A paper", authors=("A. Author",), year=2024, abstract="")
        folder = ReadingFolder(topic="t", papers=(Found(paper=paper, why="", file="a.pdf"),))
        removed = folder.marked("a.pdf", removed=True)
        assert "**removed by you**" in removed.render() and "Download these by hand" not in removed.render()
        assert removed.marked("a.pdf", removed=False) == folder

    def test_a_paper_fetched_by_hand_is_known_by_its_doi_or_most_of_its_title(self) -> None:
        rem = paper("W1", "REM Sleep, Prefrontal Theta, and the Consolidation of Human Emotional Memory")
        rem = rem.model_copy(update={"page": "https://doi.org/10.1093/cercor/bhn155"})
        flies = paper("W2", "Sleep and Synaptic Homeostasis: Structural Evidence in Drosophila")
        folder = ReadingFolder(
            topic="t", papers=(Found(paper=rem, why="", file=None), Found(paper=flies, why="", file=None))
        )
        two_columns = "Cerebral Cortex\nREM Sleep, Prefrontal Theta, and the Masaki Nishida, Jori Pearsall\n"
        two_columns += "Consolidation of Human Emotional\nMemory Sleep and Neuroimaging Laboratory"
        assert folder.match("bhn155.pdf", "doi:10.1093/cercor/bhn155\n" + two_columns) == folder.papers[0]
        assert folder.match("x.pdf", two_columns) == folder.papers[0]  # by its words, without the DOI
        assert folder.match("y.pdf", "Sleep homeostasis in mice, a review") is None
        planned = rem.download_name  # a name the finder would have given it, on some other document
        assert folder.match(planned, "An unrelated document") is None

    def test_a_page_that_names_another_files_paper_is_not_that_paper(self) -> None:
        book = paper("W1", "Theorem Proving in Lean 4")
        folder = ReadingFolder(topic="t", papers=(Found(paper=book, why="", file="book.txt"),))
        homepage = "Lean community\nRead Theorem Proving in Lean 4 to get started with mathlib."
        assert folder.match("community.html", homepage) is None
        assert folder.match("book.txt", homepage) == folder.papers[0]

    def test_a_refresh_keeps_each_paper_with_its_own_file_whatever_comes_first(self) -> None:
        book = paper("W1", "Theorem Proving in Lean 4")
        folder = ReadingFolder(topic="t", papers=(Found(paper=book, why="", file="zz-book.txt"),))
        homepage = "Lean community\nRead Theorem Proving in Lean 4 to get started with mathlib."
        refreshed = folder.refreshed(
            [("aa-community.html", homepage), ("zz-book.txt", "Theorem Proving in Lean 4")]
        )
        assert refreshed.papers[0].file == "zz-book.txt"


class TestDocumentFiles:
    def test_a_folder_stands_for_its_documents_without_the_reading_list(self, tmp_path: Path) -> None:
        for name in ("b.pdf", "a.pdf", "papers.md", "papers.json", "README.md", ".DS_Store"):
            (tmp_path / name).write_text("x")
        extra = tmp_path.parent / "extra.txt"
        assert DocumentImport.files([tmp_path, extra]) == [tmp_path / "a.pdf", tmp_path / "b.pdf", extra]

    def test_an_arxiv_record_beside_a_paper_becomes_its_reference_in_the_seed(self, tmp_path: Path) -> None:
        papers = tmp_path / "papers"
        papers.mkdir()
        (papers / "2501.12948.txt").write_text("DeepSeek-R1, a paper dated 2026 on its title page.")
        (papers / "other.txt").write_text("A paper without a record.")
        (papers / "9497.full.txt").write_text(
            "J. Neurosci. 1999\nReplay and Time Com-\npression of Spike Sequences"
        )
        record = Candidate(
            id="2501.12948", title="DeepSeek-R1", authors=("DeepSeek-AI",), year=2025, abstract=""
        )
        replay = Candidate(
            id="W1580901834",
            title="Replay and Time Compression of Spike Sequences",
            authors=(),
            year=1999,
            abstract="",
        )
        listed = (Found(paper=record, why="", file=None), Found(paper=replay, why="", file=None))
        ReadingFolder(topic="t", papers=listed).save(papers)
        files = DocumentImport.files([papers])
        assert [f.name for f in files] == ["2501.12948.txt", "9497.full.txt", "other.txt"]
        DocumentImport(files, tmp_path / "out", "A tutorial.", perspectives=(), approve=False).write()
        given = json.loads((tmp_path / "out" / "document" / "seed" / "docs" / "references.json").read_text())
        assert [(r["document"], r["year"]) for r in given] == [("2501-12948", "2025"), ("9497-full", "1999")]

    def test_the_template_models_load(self) -> None:
        assert "planner" in DocumentImport.models()


ARTICLES = b"""{"query": {"pages": [
  {"title": "Torcello", "index": 2, "touched": "2026-10-01T00:00:00Z", "extract": "Torcello is an island."},
  {"title": "Murano", "index": 1, "touched": "2026-09-30T00:00:00Z",
   "extract": "Murano  is a series of islands."},
  {"title": "Nowhere", "missing": true}
]}}"""


class TestWebShort:
    def test_a_web_citation_is_the_site_and_the_start_of_its_title(self) -> None:
        assert Candidate.web_short(
            "klarna.com", "Klarna AI assistant handles two-thirds of chats | Klarna"
        ) == ("klarna.com: Klarna AI assistant handles\u2026")
        assert Candidate.web_short("intercom.com", "Fin AI Agent Automation Rate | Intercom Help") == (
            "intercom.com: Fin AI Agent Automation\u2026"
        )
        assert Candidate.web_short("Wikipedia", "Murano") == "Wikipedia: Murano"
        assert Candidate.web_short("arxiv.org", "[2302.06590] The Impact of AI on Developers") == (
            "arxiv.org: The Impact of AI\u2026"
        )
        assert Candidate.web_short(
            "deloitte.com", "Hands Off the Task, Eyes on the Outcome | Deloitte US"
        ) == (
            "deloitte.com: Hands Off the Task\u2026"  # no comma before the ellipsis
        )
        assert Candidate.web_short("rework.com", '"AI Bank Reconciliation: How Matching Works"') == (
            "rework.com: AI Bank Reconciliation: How\u2026"
        )


class TestWikipediaSearch:
    def test_articles_in_search_order_cited_by_title_and_link(self) -> None:
        class Answering(WikipediaSearch):
            def fetch(self, url: str) -> bytes:
                return ARTICLES

        murano, torcello = Answering().search("venice islands", 5)
        assert (murano.title, torcello.title) == ("Murano", "Torcello")
        assert murano.abstract == "Murano is a series of islands." and murano.year == 2026
        assert murano.download_name == "wikipedia-murano.txt"
        reference = murano.reference("wikipedia-murano")
        assert (
            reference.short == "Wikipedia: Murano" and reference.url == "https://en.wikipedia.org/wiki/Murano"
        )

    def test_a_downloaded_article_is_its_title_and_text(self, tmp_path: Path) -> None:
        class Answering(WikipediaSearch):
            def fetch(self, url: str) -> bytes:
                page = b'{"title": "Murano", "extract": "Glass.\\n\\n== History ==\\nOld."}'
                return b'{"query": {"pages": [' + page + b"]}}"

        Answering().download(paper("x", "Murano"), tmp_path / "m.txt")
        assert (tmp_path / "m.txt").read_text() == "Murano\n\nGlass.\n\n== History ==\nOld.\n"


class TestWebPage:
    def test_a_named_page_is_cited_by_its_title_site_and_link(self) -> None:
        class Answering(WebPage):
            def fetch(self, url: str) -> bytes:
                title = b"<title>Venice and its Lagoon - UNESCO\n World Heritage</title>"
                return b"<html><head>" + title + b"</head></html>"

        page, data = Answering().record("https://whc.unesco.org/en/list/394/")
        assert page.title == "Venice and its Lagoon" and data.startswith(b"<html>")  # its site label dropped
        assert page.site == "whc.unesco.org" and page.download_name.endswith(".html")
        assert page.reference("x").url == "https://whc.unesco.org/en/list/394/"

    @staticmethod
    def pdf(info: bytes) -> bytes:
        """A one-page PDF with no text and these document properties."""
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
            b"<< " + info + b" >>",
        ]
        body = b"%PDF-1.4\n"
        offsets: list[int] = []
        for n, obj in enumerate(objects, 1):
            offsets.append(len(body))
            body += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
        xref = len(body)
        body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
        body += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
        trailer = f"trailer << /Size {len(objects) + 1} /Root 1 0 R /Info 4 0 R >>\n"
        return body + (trailer + f"startxref\n{xref}\n%%EOF\n").encode()

    def test_a_named_pdf_is_kept_as_a_pdf_under_its_title(self) -> None:
        body = self.pdf(b"/Title (The Lean 4 Theorem Prover) /CreationDate (D:20210810122917)")

        class Paper(WebPage):
            def fetch(self, url: str) -> bytes:
                return body

        page, _ = Paper().record("https://lean-lang.org/papers/lean4.pdf")
        assert page.title == "The Lean 4 Theorem Prover" and page.download_name.endswith(".pdf")
        assert page.year == 2021  # the file's creation date: the paper names none

    def test_a_named_arxiv_pdf_is_cited_by_its_abstract_pages_authors(self) -> None:
        body = self.pdf(b"/CreationDate (D:20240312)")
        abstract = (
            b'<meta name="citation_title" content="Branch-Train-MiX: Mixing Expert LLMs" />'
            b'<meta name="citation_author" content="Sukhbaatar, Sainbayar" />'
            b'<meta name="citation_author" content="Golovneva, Olga" />'
        )

        class Arxiv(WebPage):
            asked: ClassVar[list[str]] = []

            def fetch(self, url: str) -> bytes:
                self.asked.append(url)
                return abstract if "/abs/" in url else body

        page, data = Arxiv().record("https://arxiv.org/pdf/2403.07816")
        assert data == body and page.kind == "pdf" and Arxiv.asked[-1] == "https://arxiv.org/abs/2403.07816"
        assert (page.title, page.authors, page.year) == (
            "Branch-Train-MiX: Mixing Expert LLMs",
            ("Sainbayar Sukhbaatar", "Olga Golovneva"),
            2024,
        )
        assert page.reference("btx").authors == "Sukhbaatar, S., Golovneva, O."
        assert WebPage.landing("https://lean-lang.org/papers/lean4.pdf") is None

    def test_a_site_name_that_is_a_folder_of_the_address_is_no_publisher(self) -> None:
        jekyll = b'<meta property="og:site_name" content="courses" /><title>Threat Modeling</title>'
        url = "https://web.cecs.pdx.edu/~dmcgrath/courses/F26/introsec/threat-modeling.html"
        assert WebPage.metadata(url, jekyll).organisation == ""
        nvidia = b'<meta property="og:site_name" content="NVIDIA Technical Blog" />'
        assert WebPage.metadata("https://developer.nvidia.com/blog/x", nvidia).organisation == (
            "NVIDIA Technical Blog"
        )

    def test_a_blogs_schema_org_data_names_its_people_or_its_body_and_its_date(self) -> None:
        nvidia = (
            b'<meta property="og:site_name" content="NVIDIA Technical Blog" />'
            b'<script type="application/ld+json">{"@context":"https://schema.org","@graph":['
            b'{"@type":"Organization","name":"NVIDIA"},'
            b'{"@type":"Article","headline":"Dense vs. MoE Models",'
            b'"datePublished":"2026-09-15T17:00:11+00:00",'
            b'"author":{"@type":"Person","name":"Elizabeth Goodman"}}]}</script>'
        )
        said = WebPage.metadata("https://developer.nvidia.com/blog/dense-vs-moe", nvidia)
        assert (said.authors, said.year, said.title) == (("Elizabeth Goodman",), 2026, "Dense vs. MoE Models")
        honeyhive = (
            b'<script type="application/ld+json">{"@type":"Article","datePublished":"2026-11-19",'
            b'"author":{"@type":"Organization","name":"HoneyHive"}}</script>'
        )
        said = WebPage.metadata("https://www.honeyhive.ai/learn/moe", honeyhive)
        assert (said.authors, said.organisation, said.year) == ((), "HoneyHive", 2026)
        broken = b'<script type="application/ld+json">{not json</script><meta name="author" content="A. B" />'
        assert WebPage.metadata("https://x.org/p", broken).authors == ("A. B",)

    def test_a_team_named_by_open_graph_and_a_date_in_words_or_in_the_address(self) -> None:
        lmsys = (
            b'<meta property="article:published_time" content="May 5, 2025"/>'
            b'<meta property="article:author" content="The SGLang Team"/>'
            b'<meta property="article:author" content="https://facebook.com/someone"/>'
        )
        said = WebPage.metadata("https://www.lmsys.org/blog/large-scale-ep", lmsys)
        assert (said.authors, said.year) == (("The SGLang Team",), 2025)
        assert Candidate.initialled("The SGLang Team") == "The SGLang Team"  # a group, not "Team, T. S."
        assert Candidate.initialled("Leonardo de Moura") == "de Moura, L."  # not "Moura, L. d."
        assert Candidate.surname("Leonardo de Moura") == "de Moura"
        assert Candidate.initialled("Philip John Koopman Jr.") == "Koopman, P. J."  # not "Jr., P. J. K."
        assert Candidate.initialled("SurfSense Team") == "SurfSense Team"  # a body, not "Team, S."

    def test_authors_given_as_one_string_are_listed_one_each(self) -> None:
        page = Candidate(
            id="web:x",
            title="Introducing reciprocal rank fusion",
            authors=("Ryan Bogan, Martin Gaievski, Minal Shah, Fanit Kolchina",),
            year=2025,
            abstract="",
            site="opensearch.org",
        )
        assert page.reference("x").authors == "Bogan, R., Gaievski, M., Shah, M., Kolchina, F."
        surname_first = page.model_copy(update={"authors": ("Bogan, Ryan",), "site": ""})
        assert surname_first.people() == ["Bogan, Ryan"]  # one name, surname first: not split
        assert (
            Candidate.web_title(
                "MoE-Inference-Bench: Performance Evaluation | Proceedings of the SC '25 Workshops of SC"
            )
            == "MoE-Inference-Bench: Performance Evaluation"
        )
        assert WebPage.published("https://www.lmsys.org/blog/2025-05-05-large-scale-ep", b"") == 2025
        assert WebPage.published("https://x.org/posts/2024/03/a-post", b"") == 2024
        assert WebPage.published("https://x.org/items/2024-99-a", b"") == 0

    def test_a_repository_is_cited_by_its_owner_under_its_own_title(self) -> None:
        github = b'<meta property="og:site_name" content="GitHub" /><meta property="og:title" content=' + (
            b'"GitHub - deepseek-ai/DeepEP: DeepEP: an efficient expert-parallel communication library" />'
        )

        class Repository(WebPage):
            def fetch(self, url: str) -> bytes:
                return github

        page, _ = Repository().record("https://github.com/deepseek-ai/DeepEP")
        assert page.title == "DeepEP: an efficient expert-parallel communication library"
        reference = page.reference("deepep")
        assert reference.authors == "deepseek-ai" and reference.year == "n.d."

    def test_a_paper_that_names_no_one_is_looked_up_in_the_catalogue_by_its_title(self) -> None:
        body = self.pdf(
            b"/Title (DeepSpeed-MoE: Advancing Mixture-of-Experts Inference) /CreationDate (D:2022)"
        )
        work = paper("W9").model_copy(
            update={
                "title": "DeepSpeed-MoE: Advancing Mixture-of-Experts Inference",
                "authors": ("Samyam Rajbhandari", "Conglong Li"),
                "year": 2022,
                "venue": "International Conference on Machine Learning",
            }
        )

        class Catalogue:
            def catalogued(self, title: str) -> Candidate | None:
                return work if title == work.title else None

            def identified(self, doi: str) -> Candidate | None:
                return None

        class Paper(WebPage):
            def fetch(self, url: str) -> bytes:
                return body

        page, _ = Paper(Catalogue()).record("https://proceedings.mlr.press/v162/rajbhandari22a.pdf")
        reference = page.reference("deepspeed")
        assert reference.authors == "Rajbhandari, S., Li, C." and reference.year == "2022"
        assert reference.venue == "International Conference on Machine Learning"
        page, _ = Paper().record("https://proceedings.mlr.press/v162/rajbhandari22a.pdf")  # no catalogue
        assert page.reference("deepspeed").authors == "proceedings.mlr.press"

    def test_a_pdf_title_that_is_a_file_name_gives_way_to_its_first_lines(self) -> None:
        word = self.pdf(b"/Title (Microsoft Word - A computer-checked proof.doc) /Author (gonthier)")
        assert WebPage.pdf_described("https://x.se/4col.pdf", word) == PageMetadata()  # no text: nothing said
        assert WebPage.first_title("HISTORY OF INTERACTIVE THEOREM\nPROVING\nJohn Harrison") == (
            "History of Interactive Theorem Proving"
        )
        assert WebPage.first_title("Propositions as Types \u2217\nPhilip Wadler") == "Propositions as Types"
        assert WebPage.first_title("Branch-Train-MiX:\nMixing Expert LLMs\nSainbayar Sukhbaatar") == (
            "Branch-Train-MiX: Mixing Expert LLMs"
        )
        tot = "Tree of Thoughts: Deliberate Problem Solving\nwith Large Language Models\nShunyu Yao"
        assert (
            WebPage.first_title(tot)
            == "Tree of Thoughts: Deliberate Problem Solving with Large Language Models"
        )
        assert (
            WebPage.first_title("Deliberate Problem Solving\nWith Kind Regards")
            == "Deliberate Problem Solving"
        )

    def test_a_login_is_no_author(self) -> None:
        kshuttle = (
            b'<meta name="author" content="admin" /><meta property="og:site_name" content="kShuttle" />'
            b'<script type="application/ld+json">{"@type":"Article","author":{"@type":"Person",'
            b'"name":"schenkadmin"}}</script>'
        )
        said = WebPage.metadata("https://kshuttle.io/en/timeline", kshuttle)
        assert (said.authors, said.organisation) == ((), "kShuttle")
        named = kshuttle.replace(b"schenkadmin", b"Ann Lee")  # the page's next author, a name
        assert WebPage.metadata("https://kshuttle.io/en/timeline", named).authors == ("Ann Lee",)
        assert WebPage.login("Site Admin") and WebPage.login("aiacto")
        assert not any(WebPage.login(a) for a in ("Redis", "nRouter", "danah boyd", "\u5f20\u4e09"))

    def test_a_title_that_is_a_file_name_gives_way_to_the_texts_own(self) -> None:
        def title(name: str, text: str) -> str:
            return WebPage.retitled(paper("web:x", name), text).title

        ftc = "1 FEDERAL TRADE COMMISSION\u2019S PROPOSED POLICY STATEMENT July 1, 2026 I. Summary"
        assert title("ai-policy-statement_0.pdf", ftc) == (
            "Federal Trade Commission\u2019s Proposed Policy Statement"
        )
        survey = "Published in TMLR (01/2026) \n\n# The Landscape of Agentic RL: A Survey \n\nGuibin Zhang"
        assert title("6337_The_Landscape_of_Agentic_.pdf", survey) == "The Landscape of Agentic RL: A Survey"
        assert title("ai-policy-statement_0.pdf", "It begins in prose.") == "ai policy statement 0"
        assert title("Its own title", survey) == "Its own title"

    def test_a_paper_is_cited_as_its_own_quote_as_line_says(self) -> None:
        text = (
            "Please quote as: Benner, D., Janson, A. & Tan, C.-W. (2025). Less is More or More is Better?\n\n"
            "Comparing Static and Generative Recovery."
        )
        site = paper("web:x", "Please quote as: Benner").model_copy(
            update={"site": "alexandria.unisg.ch", "authors": ("alexandria.unisg.ch",), "year": 0}
        )
        own = WebPage.quoted(site, text)
        assert (own.title, own.year) == ("Less is More or More is Better?", 2025)
        assert own.authors == ("D. Benner", "A. Janson", "C.-W. Tan")
        venue = WebPage.quoted(site, "Cite this paper as: Lee, A. (2024). On Naps. Sleep, 3(2).")
        assert (venue.title, venue.authors) == ("On Naps", ("A. Lee",))
        named = site.model_copy(update={"authors": ("Ann Lee",)})
        assert WebPage.quoted(named, text) == named  # its people are known already
        assert WebPage.quoted(site, "Cite as: arXiv:2001.08361 [cs.LG]") == site

    def test_a_copyright_line_or_an_address_is_no_title(self) -> None:
        scan = (
            "() 1993 Society for Industrial Mathematics\n\nSIAM J. SCI. COMPUT.\nVol. 14, July 1993\n"
            "OO3\n\nTHE ACCURACY OF FLOATING POINT SUMMATION*\nNICHOLAS J. HIGHAMt\nAbstract. The usual"
        )
        assert WebPage.in_capitals(scan) == "The Accuracy of Floating Point Summation"
        assert WebPage.in_capitals("The GPU and the TPU run LLM code") == ""
        for none in (
            "() 1993 Society",
            "\u00a9 2024 Ann Lee",
            "Copyright (c) 2020 IEEE",
            "https://x.org/a",
            "",
        ):
            assert not WebPage.proper(none)
        assert WebPage.proper("Copyright and Artificial Intelligence, Part 3")
        address = paper("web:x", "https://x.org/high93s.pdf")
        assert WebPage.retitled(address, scan).title == "The Accuracy of Floating Point Summation"
        assert WebPage.retitled(address, "Only prose.") == address

    def test_a_line_saying_who_took_part_is_no_title(self) -> None:
        line = paper("web:x", "In collaboration with Boston Consulting Group")
        text = "# Autonomous Vehicles: \n\n# Timeline and Roadmap Ahead \n\n## W H I T E P A P E R\n"
        assert WebPage.retitled(line, text).title == "Autonomous Vehicles: Timeline and Roadmap Ahead"
        assert WebPage.proper("In Collaboration We Trust")

    def test_a_cut_title_is_made_whole_by_the_heading_it_starts(self) -> None:
        cut = paper("web:x", "The Uneven Impact of AI ...")
        assert WebPage.retitled(cut, "# Paper 24\n\n# The Uneven Impact of AI: Kenya\n").title == (
            "The Uneven Impact of AI: Kenya"
        )
        assert WebPage.retitled(cut, "# Another heading\n") == cut
        # cut by its site inside a word, and not marked as cut
        revolve = paper("web:x", "Algorithm 799: Revolve: An implementation of checkpointing f")
        whole = "Algorithm 799: Revolve: An implementation of checkpointing for the reverse mode"
        assert WebPage.retitled(revolve, f"# {whole}\n").title == whole
        complete = paper("web:x", "Algorithm 799: Revolve: An implementation of checkpointing")
        assert WebPage.retitled(complete, f"# {whole}\n") == complete  # a title the heading goes on from

    def test_a_number_or_a_revision_is_no_title(self) -> None:
        assert not WebPage.proper("389") and not WebPage.proper("v2")
        assert WebPage.proper("AI 2027") and WebPage.proper("\u8bba\u6587")
        assert Candidate.web_title("v2 - Gradient checkpointing") == "Gradient checkpointing"

    def test_a_paper_on_a_site_is_credited_to_the_authors_its_opening_names(self) -> None:
        class Works:
            def catalogued(self, title: str) -> Candidate | None:
                people = ("Andreas Griewank", "Andrea Walther")
                work = paper("W1", "Algorithm 799: revolve").model_copy(
                    update={"authors": people, "year": 2000, "venue": "ACM TOMS"}
                )
                return work if title.lower() == "algorithm 799: revolve" else None

            def identified(self, doi: str) -> Candidate | None:
                return None

        page = WebPage(Works())
        site = paper("web:x", "Algorithm 799: Revolve: An implementation").model_copy(
            update={"site": "redi.org", "authors": ("redi.org",), "year": 0}
        )
        own = page.credited(site, "# Algorithm 799\n\nWalther A.\nAndreas Griewank\n")
        assert (own.title, own.year, own.venue) == (site.title, 2000, "ACM TOMS")
        assert own.authors == ("Andreas Griewank", "Andrea Walther")
        assert page.credited(site, "A blog on what Griewank did.") == site  # not every author is named
        assert WebPage().credited(site, "Walther, Griewank") == site

    def test_a_site_is_named_by_its_own_label_and_that_is_no_pages_title(self) -> None:
        page = "<title>Summation - Reference - Ann van Lee</title>"
        page += "<meta property='og:title' content='Ann van Lee'/>"
        said = WebPage.metadata("https://annvanlee.github.io/ref/summation", page.encode())
        assert (said.title, said.organisation) == ("", "Ann van Lee")
        oecd = WebPage.metadata("https://www.oecd.org/a.html", b"<title>AI and Work | OECD</title>")
        assert oecd.organisation == "OECD"
        other = WebPage.metadata("https://x.net/a", b"<title>AI and Work | Part Two</title>")
        assert other.organisation == ""

    def test_a_page_that_names_nobody_is_known_by_the_doi_in_its_address(self) -> None:
        work = paper("W1", "Deskilling and overreliance").model_copy(
            update={"authors": ("Christopher Noessel",), "year": 2026, "venue": "AI Magazine"}
        )
        asked: list[str] = []

        class Known:
            def catalogued(self, title: str) -> Candidate | None:
                return None

            def identified(self, doi: str) -> Candidate | None:
                asked.append(doi)
                return work if doi == "10.1002/aaai.70096" else None

        said = PageMetadata(title="Deskilling and overreliance - Noessel")
        page = WebPage(Known())
        for end in ("", "/full", "?utm=1"):
            own = page.catalogued(said, f"https://onlinelibrary.wiley.com/doi/10.1002/aaai.70096{end}")
            assert (own.title, own.authors, own.year) == (work.title, work.authors, 2026)
        assert page.catalogued(said, "https://dl.acm.org/doi/10.1145/1.2") == said  # not in the catalogue
        assert page.catalogued(said, "https://example.com/post") == said and len(asked) == 4

    def test_a_pdf_names_its_author_only_in_a_byline(self) -> None:
        testimony = "The Evidence on Generative AI\nSenior Fellow\nBy Will Rinehart\u00b9\nIntroduction"
        assert WebPage.bylined(testimony) == ("Will Rinehart",)
        assert WebPage.bylined("Stand By Me\nBy the river we sat") == ()  # no name after it

    def test_a_page_names_its_authors_year_and_title_in_its_citation_metadata(self) -> None:
        page = (
            b"<html><head><title>Principia Mathematica (Stanford Encyclopedia of Philosophy)</title>"
            b'<meta name="citation_title" content="Principia Mathematica" />'
            b'<meta name="citation_author" content="Irvine, Andrew David" />'
            b'<meta content="1996/05/21" name="citation_publication_date" />'
            b'<meta name="DC.creator" content="Someone Else" /></head></html>'
        )
        said = WebPage.metadata("https://plato.stanford.edu/entries/principia-mathematica", page)
        assert said == PageMetadata(
            title="Principia Mathematica", authors=("Andrew David Irvine",), year=1996
        )
        assert WebPage.metadata(
            "https://x.net", b'<meta name="DC.creator" content="Irvine, A. D.">'
        ).authors == ("A. D. Irvine",)

    def test_a_sites_banner_is_not_the_articles_title(self) -> None:
        page = (
            b"<title>Debugging Training \xe2\x80\x94 A Book</title>"
            b'<meta name="citation_title" content="Ann Lee | Data &amp; AI, Technology" />'
            b'<meta property="og:title" content="Debugging Training" />'
        )
        assert WebPage.metadata("https://x.net", page).title == "Debugging Training"

    def test_a_named_source_is_dated_by_its_own_metadata_not_the_day_it_was_fetched(self) -> None:
        nature = b'<meta name="dc.date" content="2023-12-14"/>'
        nature += b'<meta name="citation_publication_date" content="2024/01"/>'
        assert WebPage.published("https://www.nature.com/articles/x", nature) == 2024
        assert (
            WebPage.published("https://x.net/post", b'<meta itemprop="datePublished" content="2025-07-15"/>')
            == 2025
        )
        assert WebPage.published("https://arxiv.org/pdf/2310.06770", b"") == 2023
        assert WebPage.published("https://lean-lang.org/papers/lean4.pdf", b"") == 0


class Answering(TavilySearch):
    """Tavily with canned answers: what it was asked, and no network."""

    def __init__(self, answers: dict[str, bytes]) -> None:
        super().__init__(key="test-key")
        self.asked: list[tuple[str, BaseModel]] = []
        self._answers = answers

    def post(self, path: str, body: BaseModel) -> bytes:
        self.asked.append((path, body))
        return self._answers[path]


class TestTavilySearch:
    def test_a_page_address_loses_its_language_and_tracking_parameters(self) -> None:
        google = "https://developers.google.com/search/docs/consolidate-duplicate-urls?hl=zh-TW"
        assert (
            TavilySearch.cleaned(google)
            == "https://developers.google.com/search/docs/consolidate-duplicate-urls"
        )
        study = "https://www.anthropic.com/research/agentic-misalignment?source=post_page-----cfe3429618d7"
        assert TavilySearch.cleaned(study) == "https://www.anthropic.com/research/agentic-misalignment"
        assert TavilySearch.cleaned("https://x.se/a?id=7&utm_source=n") == "https://x.se/a?id=7"

    RESULTS = json.dumps(
        {
            "results": [
                {
                    "url": "https://actv.avmspa.it/en/tickets",
                    "title": "ACTV  Tickets",
                    "content": "Fares  and passes.",
                    "score": 0.9,
                    "raw_content": None,
                },
                {
                    "url": "https://www.example-blog.com/venice",
                    "title": "Venice tips",
                    "content": "Go early.",
                    "published_date": "2025-04-01",
                    "score": 0.5,
                },
            ],
            "answer": None,
        }
    ).encode()

    def test_pages_are_cited_by_their_site_title_and_link(self) -> None:
        search = Answering({"/search": self.RESULTS})
        actv, blog = search.search("venice vaporetto tickets", 30)
        path, body = search.asked[0]
        assert path == "/search" and body.model_dump()["max_results"] == 20  # the service's most
        assert (actv.id, actv.title, actv.site, actv.year) == (
            "web:https://actv.avmspa.it/en/tickets",
            "ACTV Tickets",
            "actv.avmspa.it",
            0,  # no date given: none made up
        )
        assert actv.abstract == "Fares and passes." and actv.kind == "txt" and blog.year == 2025
        assert blog.site == "example-blog.com" and search.titled("ACTV Tickets") is None
        reference = actv.model_copy(update={"standing": Standing.OFFICIAL}).reference("actv")
        assert reference.venue == "actv.avmspa.it (official)" and reference.url == actv.page
        assert reference.year == "n.d."

    def test_a_page_downloads_as_its_title_link_and_text(self, tmp_path: Path) -> None:
        text = (
            b'{"results": [{"url": "https://actv.avmspa.it/en/tickets", "raw_content": "A 24-hour pass..."}]}'
        )
        page = Answering({"/search": self.RESULTS, "/extract": text}).search("q", 1)[0]
        Answering({"/extract": text}).download(page, tmp_path / "p.txt")
        assert (
            tmp_path / "p.txt"
        ).read_text() == "ACTV Tickets\nhttps://actv.avmspa.it/en/tickets\n\nA 24-hour pass...\n"
        with pytest.raises(OSError, match="no text"):
            Answering({"/extract": b'{"results": [], "failed_results": [{"url": "x"}]}'}).download(
                page, tmp_path / "q.txt"
            )

    def test_an_extract_that_lost_its_dates_is_taken_again_and_what_stays_lost_is_marked(
        self, tmp_path: Path
    ) -> None:
        def text(content: str) -> bytes:
            return json.dumps({"results": [{"url": "https://e.eu/a", "raw_content": content}]}).encode()

        class Twice(Answering):
            def __init__(self, first: str, second: str) -> None:
                super().__init__({})
                self._texts = [text(first), text(first), text(second)]

            def post(self, path: str, body: BaseModel) -> bytes:
                self.asked.append((path, body))
                return self._texts.pop(0)

        page = Answering({"/search": self.RESULTS}).search("q", 1)[0]
        page = page.model_copy(update={"page": "https://e.eu/a?from=09"})
        lost, whole = "It applies as of . Set into law by , too.", "It applies as of 9 December 2026."
        for second, kept in (
            (whole, whole),
            (lost, f"as of {Holes.MARK}. Set into law by {Holes.MARK}, too."),
        ):
            search = Twice(lost, second)
            search.download(page, tmp_path / "p.txt")
            assert search.asked[-1][1].model_dump()["urls"] == ["https://e.eu/a"]  # without its query
            assert kept in (tmp_path / "p.txt").read_text()
        assert Holes.count("a mind of . . . its own, up by .38 points") == 0  # an ellipsis, a decimal

    def test_an_arxiv_page_is_dated_by_its_id(self) -> None:
        answer = json.dumps(
            {
                "results": [
                    {"url": "https://arxiv.org/abs/2001.08361", "title": "Scaling Laws", "content": "Loss."}
                ]
            }
        ).encode()
        (kaplan,) = Answering({"/search": answer}).search("scaling laws", 3)
        assert kaplan.year == 2020
        assert kaplan.kind == "pdf" and kaplan.pdfs == (
            "https://arxiv.org/pdf/2001.08361",
        )  # the paper itself

    def test_a_kept_page_is_described_by_its_own_metadata_when_it_has_any(self) -> None:
        class Pages(Answering):
            def fetch(self, url: str) -> bytes:
                if "refused" in url:
                    raise OSError("403")
                author = b'<meta property="og:title" content="Hilbert\'s Program | SEP" />'
                author += b'<meta name="citation_author" content="Zach, Richard">'
                return author + b'<meta name="citation_publication_date" content="2003/07/31">'

        search = Pages({})
        page = Candidate(
            id="web:x",
            title="Hilbert's Program",
            authors=("plato.stanford.edu",),
            year=0,
            abstract="",
            site="plato.stanford.edu",
            page="https://plato.stanford.edu/entries/hilbert-program",
        )
        zach = search.described(page)
        assert (zach.title, zach.authors, zach.year) == ("Hilbert's Program", ("Richard Zach",), 2003)
        reference = zach.reference("hilbert")
        assert (reference.authors, reference.year) == ("Zach, R.", "2003")
        assert reference.short == "plato.stanford.edu: Hilbert's Program"
        refused = page.model_copy(update={"page": "https://refused.org/x"})
        assert search.described(refused) == refused

    def test_a_paper_whose_site_refuses_programs_is_found_in_the_catalogue_by_its_title(self) -> None:
        work = paper("W1", "MoE-Inference-Bench: Performance Evaluation").model_copy(
            update={"authors": ("Krishna Teja Chitty-Venkata",), "year": 2025, "venue": "SC"}
        )

        class Catalogue:
            def catalogued(self, title: str) -> Candidate | None:
                return work if title == work.title else None

            def identified(self, doi: str) -> Candidate | None:
                return None

        class Refusing(Answering):
            def __init__(self) -> None:
                super().__init__({})
                self._catalogue = Catalogue()

            def fetch(self, url: str) -> bytes:
                raise OSError("403")

        found = Candidate(
            id="web:acm",
            title="MoE-Inference-Bench: Performance Evaluation | Proceedings of the SC '25 Workshops",
            authors=("dl.acm.org",),
            year=0,
            abstract="",
            site="dl.acm.org",
            page="https://dl.acm.org/doi/10.1145/3731599.3767706",
        )
        reference = Refusing().described(found).reference("bench")
        assert (reference.authors, reference.year, reference.venue) == ("Chitty-Venkata, K. T.", "2025", "SC")
        assert reference.title == "MoE-Inference-Bench: Performance Evaluation"

    def test_a_title_loses_the_tags_and_site_label_the_search_gives_it(self) -> None:
        assert Candidate.web_title("Propositions as Types - Informatics Homepages Server") == (
            "Propositions as Types"
        )
        assert Candidate.web_title(
            "[PDF] A computer-checked proof of the Four Colour Theorem 1 The story"
        ) == ("A computer-checked proof of the Four Colour Theorem 1 The story")
        assert Candidate.web_title(
            "N.G. de Bruijn (1918\u20132012) and his Road to Automath ... - SciSpace"
        ) == ("N.G. de Bruijn (1918\u20132012) and his Road to Automath ...")
        google = "How to Write Meta Descriptions | Google Search Central | Documentation"
        assert Candidate.web_title(google) == "How to Write Meta Descriptions"
        long = "Gödel and the limits of logic - what the incompleteness theorems mean for mathematics"
        assert Candidate.web_title(long) == long  # a long tail is the title's own

    def test_without_a_key_it_says_which_one_is_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(TavilySearch.KEY, raising=False)
        with pytest.raises(OSError, match="TAVILY_API_KEY"):
            TavilySearch().search("venice", 3)


class TestThreads:
    async def test_the_picks_cover_the_threads_and_say_what_kind_of_site_they_are(
        self, tmp_path: Path
    ) -> None:
        asked: list[PickRequest] = []

        def pick(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            assert isinstance(payload, PickRequest)
            asked.append(payload)
            return ReadingList(
                papers=[PickedPaper(id="1", why="fares", covers=1, standing=Standing.OFFICIAL)]
            )

        worker = ScriptedWorker(
            {
                SearchQueries: lambda payload, toolbox: SearchQueries(
                    threads=["getting around", "what to see"], queries=["vaporetto"]
                ),
                ReadingList: pick,
                Coverage: lambda payload, toolbox: Coverage(threads=[]),
            }
        )
        search = FakeSearch({"vaporetto": [paper("1"), paper("2")]})
        folder = await PaperFinder(worker, search, queries=8, reader=FakeReader()).find(
            "Venice", "a first-time visitor", 5, tmp_path
        )
        assert [(t.number, t.question) for t in asked[0].threads] == [
            (1, "getting around"),
            (2, "what to see"),
        ]
        assert asked[0].brief == ""  # no brief of the user's: the plan works from the topic
        (found,) = folder.papers
        assert (found.covers, found.paper.standing) == ("getting around", Standing.OFFICIAL)
        listing = folder.render()
        assert "(official)" in listing and "Covers: getting around" in listing
        # the picker's word isn't enough: covered only with a passage the check finds in the source
        assert "**Threads no source covers:** getting around; what to see" in listing
        undated = folder.model_copy(
            update={
                "papers": (found.model_copy(update={"paper": found.paper.model_copy(update={"year": 0})}),)
            }
        )
        assert "(A. Author, n.d.)" in undated.render()

    async def test_the_threads_the_user_approved_are_searched_for_as_they_are(self, tmp_path: Path) -> None:
        planned: list[QueryRequest] = []

        def plan(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            assert isinstance(payload, QueryRequest)
            planned.append(payload)
            return SearchQueries(threads=["a reworded question"], queries=["vaporetto"])

        def pick(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            assert isinstance(payload, PickRequest)
            assert [t.question for t in payload.threads] == ["what it costs"]
            return ReadingList(papers=[PickedPaper(id="1", why="fares", covers=1)])

        worker = ScriptedWorker(
            {SearchQueries: plan, ReadingList: pick, Coverage: lambda p, t: Coverage(threads=[])}
        )
        finder = PaperFinder(
            worker, FakeSearch({"vaporetto": [paper("1")]}), reader=FakeReader(), threads=("what it costs",)
        )
        folder = await finder.find("Venice", "a visitor", 5, tmp_path)
        assert planned[0].threads == ("what it costs",) and folder.threads == ("what it costs",)


class TestBrief:
    async def test_the_users_brief_reaches_the_plan_and_the_picker(self, tmp_path: Path) -> None:
        planned: list[BaseModel] = []

        def plan(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            planned.append(payload)
            return SearchQueries(threads=["costs"], queries=["vaporetto"])

        def pick(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            planned.append(payload)
            return ReadingList(papers=[PickedPaper(id="1", why="costs", covers=1)])

        def check(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            planned.append(payload)
            return Coverage(threads=[])

        worker = ScriptedWorker({SearchQueries: plan, ReadingList: pick, Coverage: check})
        brief = "Cover what scaling costs and who pays."
        finder = PaperFinder(
            worker, FakeSearch({"vaporetto": [paper("1")]}), brief=brief, reader=FakeReader()
        )
        await finder.find("LLM scaling", "ML", 5, tmp_path)
        query, picking, checking = planned
        assert isinstance(query, QueryRequest) and query.brief == brief
        assert isinstance(picking, PickRequest) and picking.brief == brief
        assert isinstance(checking, CoverageRequest) and checking.brief == brief


class TextSearch(FakeSearch):
    """Downloads each page as its text."""

    def __init__(
        self,
        results: dict[str, list[Candidate]],
        texts: dict[str, str],
        titles: dict[str, Candidate] | None = None,
    ) -> None:
        super().__init__(results, titles)
        self._texts = texts

    def download(self, paper: Candidate, path: Path) -> None:
        self.downloaded.append(paper.id)
        path.write_text(self._texts[paper.id])


class TestFollowUp:
    TEXTS: ClassVar[dict[str, str]] = {
        "fares": "A single vaporetto ticket costs 9.50 euros and lasts 75 minutes.",
        "museums": "The Doge's Palace is open daily from 9 to 18, and the Accademia closes on Mondays.",
    }

    def worker(
        self, coverage: list[Coverage], asked: list[BaseModel]
    ) -> tuple[ScriptedWorker, list[PickRequest]]:
        picks: list[PickRequest] = []

        def pick(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            assert isinstance(payload, PickRequest)
            picks.append(payload)
            return ReadingList(papers=[PickedPaper(id=c.id, why="it answers") for c in payload.candidates])

        def check(payload: BaseModel, toolbox: Toolbox | None) -> BaseModel:
            asked.append(payload)
            return coverage[len(asked) - 1]

        plan = SearchQueries(threads=["what it costs", "what to see"], queries=["vaporetto"])
        return ScriptedWorker(
            {SearchQueries: lambda payload, toolbox: plan, ReadingList: pick, Coverage: check}
        ), picks

    async def test_an_uncovered_thread_is_searched_again_and_picked_for_alone(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        fares, museums = paper("fares", "Fares"), paper("museums", "Museums")
        coverage = [
            Coverage(
                threads=[
                    ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote="costs 9.50 euros and lasts"),
                    ThreadAnswer(thread=2, queries=["venice museum hours"]),
                ]
            ),
            Coverage(
                threads=[
                    ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote="costs 9.50 euros and lasts"),
                    ThreadAnswer(
                        thread=2, file="author-2024-museums.pdf", quote="the Accademia closes on Mondays"
                    ),
                ]
            ),
        ]
        worker, picks = self.worker(coverage, asked)
        search = TextSearch({"vaporetto": [fares], "venice museum hours": [fares, museums]}, self.TEXTS)
        folder = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        first, _ = asked
        assert isinstance(first, CoverageRequest)
        assert [s.text for s in first.sources] == [self.TEXTS["fares"]]
        follow = picks[1]  # only the new page, for the thread still open
        assert [c.id for c in follow.candidates] == ["museums"] and follow.papers == 1
        assert [(t.number, t.question) for t in follow.threads] == [(2, "what to see")]
        assert [f.paper.id for f in folder.papers] == ["fares", "museums"]
        assert folder.progress == (1, 2)
        listing = folder.render()
        assert "1 of 2 after the first search, 2 after 1 more round." in listing
        assert "no source covers" not in listing

    async def test_a_passage_not_in_the_source_covers_nothing_and_a_round_that_adds_nothing_ends_it(
        self, tmp_path: Path
    ) -> None:
        asked: list[BaseModel] = []
        invented = ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote="tickets are free on Sundays")
        coverage = [
            Coverage(threads=[invented, ThreadAnswer(thread=2, queries=["venice museum hours"])]),
            Coverage(threads=[invented, ThreadAnswer(thread=2, queries=["venice sights"])]),
        ]
        worker, _ = self.worker(coverage, asked)
        search = TextSearch(
            {"vaporetto": [paper("fares")], "venice museum hours": [paper("museums")]}, self.TEXTS
        )
        folder = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        assert len(asked) == 2 and folder.progress == (0, 0)  # the last search added nothing: no third check
        assert folder.answered == ()
        assert "**Threads no source covers:** what it costs; what to see" in folder.render()

    async def test_rounds_that_add_sources_but_cover_nothing_end_it_after_two(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        open_ = ("venice museum hours", "venice sights", "venice art")
        coverage = [Coverage(threads=[ThreadAnswer(thread=2, queries=[q])]) for q in open_]
        worker, _ = self.worker(coverage, asked)
        search = TextSearch(
            {"vaporetto": [paper("fares")], open_[0]: [paper("museums")], open_[1]: [paper("sights")]},
            {**self.TEXTS, "sights": "The sights."},
        )
        folder = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        assert folder.progress == (0, 0, 0) and len(folder.papers) == 3

    async def test_a_quote_that_is_only_a_link_covers_nothing(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        texts = {
            **self.TEXTS,
            "fares": "See [The Decreasing Value of Chain of Thought](https://arxiv.org/abs/2506.07142)",
        }
        link = "[The Decreasing Value of Chain of Thought](https://arxiv.org/abs/2506.07142)"
        coverage = [Coverage(threads=[ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=link)])]
        worker, _ = self.worker(coverage, asked)
        search = TextSearch({"vaporetto": [paper("fares")]}, texts)
        folder = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        assert folder.answered == ()


class TestWeakEvidence:
    """A thread can be covered and rest on an abstract, one old study or a blog (ai-products, 2026-12-24)."""

    async def test_a_covered_thread_on_weak_evidence_is_searched_for_once_more(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        weak = ThreadAnswer(
            thread=1, file="author-2024-old.pdf", quote="Automation is misused.", weak="one study, 1997"
        )
        seen = ThreadAnswer(thread=2, file="author-2024-old.pdf", quote="Operators overrely on it.")
        strong = ThreadAnswer(thread=1, file="author-2024-new.pdf", quote="Cognitive forcing reduced it.")
        still = weak.model_copy(update={"known": ["The best-known study"]})
        texts = {
            "old": "Automation is misused. Operators overrely on it.",
            "new": "Cognitive forcing reduced it.",
        }
        for last, answered in ((strong, "author-2024-new.pdf"), (still, "author-2024-old.pdf")):
            asked.clear()
            coverage = [Coverage(threads=[still, seen]), Coverage(threads=[last, seen])]
            worker, picks = TestFollowUp().worker(coverage, asked)
            search = TextSearch(
                {"vaporetto": [paper("old", "Old")]}, texts, {"The best-known study": paper("new", "New")}
            )
            folder = await PaperFinder(worker, search, reader=FakeReader()).find("T", "k", 5, tmp_path)
            assert [t.number for t in picks[1].threads] == [1] and len(asked) == 2  # once, never again
            assert folder.progress == (2, 2) and folder.answered[0].file == answered
            assert ("**Weak evidence: one study, 1997.**" in folder.render()) == (last is still)
            assert "(only 7 words" in folder.render()


class TestOriginals:
    LONG: ClassVar[str] = "word " * 700

    class Web(Answering):
        """A web search whose PDFs and pages are these texts, by address."""

        def __init__(self, links: tuple[str, ...], texts: dict[str, str], pages: list[Candidate]) -> None:
            super().__init__({})
            self._links, self._texts, self._pages = links, texts, pages

        def pdfs(self, title: str) -> tuple[str, ...]:
            return self._links

        def search(self, query: str, limit: int) -> list[Candidate]:
            return self._pages

        def download(self, paper: Candidate, path: Path) -> None:
            text = self._texts.get(paper.pdfs[0] if paper.pdfs else paper.page)
            if text is None:
                raise OSError("403")
            path.write_text(text)

    class Records:
        def __init__(self, *known: Candidate) -> None:
            self._known = known

        def numbered(self, id: str) -> Candidate | None:
            return next((c for c in self._known if c.id == id), None)

        def catalogued(self, title: str) -> Candidate | None:
            return next((c for c in self._known if c.title == title), None)

        def identified(self, doi: str) -> Candidate | None:
            return None

    def originals(
        self,
        *known: Candidate,
        links: tuple[str, ...] = (),
        texts: dict[str, str] | None = None,
        pages: list[Candidate] | None = None,
    ) -> Originals:
        records = self.Records(*known)
        return Originals(records, records, self.Web(links, texts or {}, pages or []), FakeReader())

    def test_a_blogs_summary_gives_way_to_the_paper_it_links_to_and_names(self, tmp_path: Path) -> None:
        study = paper("2611.33050", "Worth the Wait? Streaming and Judgments").model_copy(
            update={"pdfs": ("https://arxiv.org/pdf/2611.33050",)}
        )
        other = paper("2001.08361", "Scaling Laws").model_copy(update={"pdfs": ("https://x.org/s",)})
        blog = paper("web:b", "How Streaming Affects Ratings").model_copy(
            update={"site": "b.com", "kind": "txt"}
        )
        text = "Summary of Worth the Wait? Streaming and Judgments (https://arxiv.org/abs/2611.33050v1)."
        (tmp_path / "b.txt").write_text(f"{text} See https://arxiv.org/abs/2001.08361 too.")
        found = self.originals(study, other, texts={study.pdfs[0]: f"{study.title}\n{self.LONG}"})
        better = found.of(blog, tmp_path, "b.txt")
        assert better is not None and better[0] == study and (tmp_path / better[1]).is_file()
        (tmp_path / "b.txt").write_text(f"{text} {self.LONG}")
        assert found.of(blog, tmp_path, "b.txt") is None  # long enough itself

    def test_another_sites_page_of_an_arxiv_paper_gives_way_to_the_paper(self, tmp_path: Path) -> None:
        study = paper("2010.06192", "Revisiting BFloat16 Training").model_copy(update={"pdfs": ("whole",)})
        assert Candidate.web_title(f"Paper page - {study.title}") == study.title
        page = paper("web:hf", study.title).model_copy(
            update={
                "site": "huggingface.co",
                "kind": "txt",
                "page": "https://huggingface.co/papers/2010.06192",
            }
        )
        (tmp_path / "hf.txt").write_text(f"# {study.title}\n\nThe abstract.")
        found = self.originals(study, texts={"whole": f"{study.title}\n{self.LONG}"})
        better = found.of(page, tmp_path, "hf.txt")
        assert better is not None and better[0] == study

    def test_a_poster_or_an_abstract_gives_way_only_to_the_longer_text_of_that_work(
        self, tmp_path: Path
    ) -> None:
        work = paper("W1", "Guidelines for Human-AI Interaction").model_copy(update={"pdfs": ("poster",)})
        (tmp_path / "p.pdf").write_text("Guidelines for Human-AI Interaction: the poster.")
        texts = {
            "poster": "Guidelines for Human-AI Interaction: the poster.",
            "citing": f"Other\n{self.LONG}",
        }
        assert self.originals(links=("citing",), texts=texts).of(work, tmp_path, "p.pdf") is None
        assert [p.name for p in tmp_path.iterdir()] == ["p.pdf"]  # what was tried is cleared away
        texts["whole"] = f"{work.title}\n{self.LONG}"
        better = self.originals(links=("citing", "whole"), texts=texts).of(work, tmp_path, "p.pdf")
        assert better is not None and better[0].pdfs == ("whole",)
        page = paper("web:c", work.title).model_copy(update={"site": "policycommons.net"})
        again = self.originals(work, links=("whole",), texts=texts).of(page, tmp_path, "p.pdf")
        assert again is not None and again[0].site == ""  # the work's own record, not the page's

    async def test_a_refused_paper_is_read_from_a_page_that_has_it_under_its_own_record(
        self, tmp_path: Path
    ) -> None:
        review = paper("broken", "Automation bias: a systematic review")
        page = paper("web:pmc", "Automation bias: a systematic review - PMC").model_copy(
            update={"page": "https://pmc.gov/1", "site": "pmc.gov"}
        )
        texts = {page.page: "Automation bias\n\nThe abstract."}
        find = PaperFinder(
            ScriptedWorker({}),
            FakeSearch({}),
            reader=FakeReader(),
            originals=self.originals(texts=texts, pages=[page]),
        )
        (kept,) = await find.download([Found(paper=review, why="w", file=None)], tmp_path)
        assert kept.file is not None and kept.words == 4 and kept.paper.authors == review.authors
        assert kept.paper.page == page.page and kept.paper.reference("r").venue == ""

    def test_a_page_whose_title_goes_on_is_another_text(self) -> None:
        wanted = ["defeating", "nondeterminism"]
        for title in (
            "Defeating Nondeterminism",
            "Defeating Nondeterminism - PMC",
            "Defeating Nondeterminism | A | B",
        ):
            assert Originals.titled(title, wanted)
        for title in (
            "Defeating Nondeterminism: Same Prompt, Same Answer",
            "Defeating Nondeterminism in Practice",
        ):
            assert not Originals.titled(title, wanted)


class TestCoverageKept:
    """A passage plain code found in its source stays found: the coverage check is a sampled model, and the
    last check's count lost covered threads (seo-small-sites 3, 7, 6, 2026-12-16)."""

    TEXTS = TestFollowUp.TEXTS

    async def test_a_thread_a_later_check_misses_stays_covered(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        fares = ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote="costs 9.50 euros and lasts")
        museums = ThreadAnswer(
            thread=2, file="author-2024-museums.pdf", quote="the Accademia closes on Mondays"
        )
        coverage = [
            Coverage(threads=[fares, ThreadAnswer(thread=2, queries=["venice museum hours"])]),
            Coverage(threads=[ThreadAnswer(thread=1, queries=["fares"]), museums]),  # misses the fares now
        ]
        worker, _ = TestFollowUp().worker(coverage, asked)
        search = TextSearch(
            {"vaporetto": [paper("fares", "Fares")], "venice museum hours": [paper("museums", "Museums")]},
            self.TEXTS,
        )
        folder = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        assert folder.progress == (1, 2)
        assert [c.thread for c in folder.answered] == ["what it costs", "what to see"]
        (finder_round,) = folder.rounds
        assert finder_round.by == SearchRound.FINDER and finder_round.queries == ("venice museum hours",)
        assert finder_round.added == ("author-2024-museums.pdf",)


class TestAskedSearch:
    """What a person (or their stand-in) asks for at the sources pause: searched, picked for, added, and the
    threads checked again."""

    TEXTS = TestFollowUp.TEXTS

    async def test_asked_lines_are_searched_picked_for_and_the_threads_checked_again(
        self, tmp_path: Path
    ) -> None:
        asked: list[BaseModel] = []
        fares = ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote="costs 9.50 euros and lasts")
        museums = ThreadAnswer(
            thread=2, file="author-2024-museums.pdf", quote="the Accademia closes on Mondays"
        )
        coverage = [
            Coverage(threads=[fares, ThreadAnswer(thread=2)]),
            Coverage(threads=[ThreadAnswer(thread=1), museums]),
        ]
        worker, picks = TestFollowUp().worker(coverage, asked)
        search = TextSearch(
            {
                "vaporetto": [paper("fares", "Fares")],
                "accademia opening hours": [paper("fares", "Fares"), paper("museums", "Museums")],
            },
            self.TEXTS,
        )
        first = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        assert first.progress == (1,)  # nothing more to search for: the check named no query
        again = PaperFinder(worker, search, reader=FakeReader(), threads=("what it costs", "what to see"))
        folder = await again.more("Venice", "a visitor", ["accademia  opening hours", ""], "you", tmp_path)
        pick = picks[-1]
        assert pick.asked == ("accademia opening hours",)
        assert [c.id for c in pick.candidates] == ["museums"]  # found before: not offered again
        assert [f.paper.id for f in folder.papers] == ["fares", "museums"]
        assert folder.progress == (1, 2)
        assert [c.thread for c in folder.answered] == ["what it costs", "what to see"]
        assert ReadingFolder.load(tmp_path) == folder
        assert "**Searched for you:** accademia opening hours. Added: `author-2024-museums.pdf`." in (
            folder.render()
        )

    async def test_a_search_a_change_set_off_leaves_the_threads_as_they_are(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        worker, _ = TestFollowUp().worker([Coverage(threads=[])], asked)
        search = TextSearch(
            {"vaporetto": [paper("fares", "Fares")], "accademia": [paper("museums", "Museums")]}, self.TEXTS
        )
        first = await PaperFinder(worker, search, reader=FakeReader()).find(
            "Venice", "a visitor", 5, tmp_path
        )
        folder = await PaperFinder(worker, search, reader=FakeReader()).more(
            "Venice", "a visitor", ["accademia"], "you", tmp_path, check=False
        )
        assert folder.rounds[-1].added == ("author-2024-museums.pdf",)
        assert len(asked) == 1 and folder.threads == first.threads and folder.answered == first.answered

    async def test_a_search_that_finds_nothing_new_says_so(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        worker, _ = TestFollowUp().worker([Coverage(threads=[])], asked)
        search = TextSearch({"vaporetto": [paper("fares", "Fares")]}, self.TEXTS)
        await PaperFinder(worker, search, reader=FakeReader()).find("Venice", "a visitor", 5, tmp_path)
        folder = await PaperFinder(worker, search, reader=FakeReader()).more(
            "Venice", "a visitor", ["vaporetto"], "the stand-in", tmp_path
        )
        assert [f.paper.id for f in folder.papers] == ["fares"] and len(asked) == 1  # no new check
        assert "**Searched for the stand-in:** vaporetto. Added: nothing new." in folder.render()


class TestKnownTitles:
    """The web has no catalogue of titles, so the planner's well-known papers are looked up in the scholarly
    indexes (2026-11-26: two runs where 11 such papers were added by hand)."""

    class Down(FakeSearch):
        def titled(self, title: str) -> Candidate | None:
            raise OSError("index down")

    def test_a_title_is_looked_up_in_the_first_index_that_has_it(self) -> None:
        ragas = paper("2309.15217", "Ragas")
        later = FakeSearch({}, {"Ragas": paper("W1", "Ragas"), "ARES": paper("W2", "ARES")})
        web = TavilySearch(papers=(self.Down({}), FakeSearch({}, {"Ragas": ragas}), later))
        assert web.titled("Ragas") == ragas  # an index that is down is passed over
        assert web.titled("ARES") == paper("W2", "ARES") and web.titled("Unknown") is None
        assert TavilySearch().titled("Ragas") is None

    def test_an_index_paper_downloads_as_its_pdf_and_keeps_its_record(self, tmp_path: Path) -> None:
        class Fetched(TavilySearch):
            def fetch(self, url: str) -> bytes:
                return b"%PDF-1.5" if url == "https://arxiv.org/pdf/2309.15217" else b""

        ragas = paper("2309.15217", "Ragas").model_copy(
            update={"pdfs": ("https://arxiv.org/pdf/2309.15217",)}
        )
        web = Fetched()
        web.download(ragas, tmp_path / "ragas.pdf")
        assert (tmp_path / "ragas.pdf").read_bytes() == b"%PDF-1.5" and web.described(ragas) == ragas
        with pytest.raises(OSError):  # a closed paper: listed for the user, never extracted as a page
            web.download(paper("W9", "Closed"), tmp_path / "closed.pdf")

    async def test_a_paper_found_by_title_and_by_its_web_page_is_one_candidate(self, tmp_path: Path) -> None:
        pdf = ("https://arxiv.org/pdf/2305.20050",)
        verify = paper("2305.20050", "Let's Verify Step by Step").model_copy(update={"pdfs": pdf})
        page = paper("web:https://arxiv.org/abs/2305.20050", "Let's Verify").model_copy(update={"pdfs": pdf})
        search = FakeSearch({"verifiers": [page, paper("1")]}, {"Let's Verify Step by Step": verify})
        found, asked = finder(["2305.20050"], search)
        await found.find("topic", "ML", 5, tmp_path)
        assert [c.id for c in asked[0].candidates] == ["2305.20050", "1"]

    async def test_a_follow_up_round_looks_up_the_titles_named_for_a_gap(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        texts = {
            **TestFollowUp.TEXTS,
            "2410.21819": "Self-preference bias makes a judge favour its own text.",
        }
        quote = "costs 9.50 euros and lasts"
        coverage = [
            Coverage(
                threads=[
                    ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=quote),
                    ThreadAnswer(thread=2, queries=["judge bias"], known=["Self-Preference Bias"]),
                ]
            ),
            Coverage(
                threads=[
                    ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=quote),
                    ThreadAnswer(
                        thread=2,
                        file="author-2024-self-preference-bias.pdf",
                        quote="makes a judge favour its own",
                    ),
                ]
            ),
        ]
        worker, picks = TestFollowUp().worker(coverage, asked)
        bias = paper("2410.21819", "Self-Preference Bias")
        search = TextSearch({"vaporetto": [paper("fares", "Fares")]}, texts, {"Self-Preference Bias": bias})
        folder = await PaperFinder(worker, search, reader=FakeReader()).find("judges", "ML", 5, tmp_path)
        assert [c.id for c in picks[1].candidates] == ["2410.21819"]  # found by its title, not the query
        assert folder.progress == (1, 2)

    async def test_a_named_title_no_index_has_is_searched_for(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        texts = {**TestFollowUp.TEXTS, "web:aicyberchallenge": "Team Atlanta won the final, finding 54 bugs."}
        quote = "costs 9.50 euros and lasts"
        coverage = [
            Coverage(
                threads=[
                    ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=quote),
                    ThreadAnswer(thread=2, known=["AIxCC Final Competition Results"]),
                ]
            ),
            Coverage(threads=[ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=quote)]),
        ]
        worker, picks = TestFollowUp().worker(coverage, asked)
        results = paper("web:aicyberchallenge", "AIxCC Results")
        search = TextSearch(
            {"vaporetto": [paper("fares", "Fares")], "AIxCC Final Competition Results": [results]}, texts
        )
        await PaperFinder(worker, search, reader=FakeReader()).find("AI security", "ML", 5, tmp_path)
        assert [c.id for c in picks[1].candidates] == ["web:aicyberchallenge"]

    async def test_a_named_title_found_before_but_not_picked_is_offered_again(self, tmp_path: Path) -> None:
        asked: list[BaseModel] = []
        quote = "costs 9.50 euros and lasts"
        fares = ThreadAnswer(thread=1, file="author-2024-fares.pdf", quote=quote)
        coverage = [
            Coverage(threads=[fares, ThreadAnswer(thread=2, known=["Fares", "Self-Preference Bias"])]),
            Coverage(threads=[fares]),
        ]
        worker, picks = TestFollowUp().worker(coverage, asked)
        pdf = ("https://arxiv.org/pdf/2410.21819",)
        bias = paper("2410.21819", "Self-Preference Bias").model_copy(update={"pdfs": pdf})
        page = paper("web:bias", "Self-Preference Bias").model_copy(update={"pdfs": pdf})
        search = TextSearch(
            {"vaporetto": [paper("fares", "Fares"), page]},
            {**TestFollowUp.TEXTS, "web:bias": "A judge's own text."},
            {"Self-Preference Bias": bias, "Fares": paper("fares", "Fares")},
        )
        await PaperFinder(worker, search, reader=FakeReader()).find("judges", "ML", 1, tmp_path)
        assert [c.id for c in picks[0].candidates] == ["fares", "web:bias"]
        assert [c.id for c in picks[1].candidates] == ["web:bias"]  # not the one held already


class TestWiderTitles:
    """A well-known paper the run's service lacks is looked up further (rsi-requirements, 2026-12-08: Good
    1965 and Schmidhuber's Goedel machine, not on arXiv, added by hand)."""

    GOOD = "Speculations Concerning the First Ultraintelligent Machine"
    PDF = "https://example.edu/~good/speculations.pdf"
    FOUND = json.dumps(
        {
            "results": [
                {"url": PDF, "title": GOOD, "content": "I. J. Good, 1965."},
                {"url": "https://example.org/essay.pdf", "title": "On superintelligence", "content": "Good"},
                {"url": "https://example.org/good-1965", "title": GOOD, "content": "a page about it"},
            ]
        }
    ).encode()

    class Catalogue:
        def catalogued(self, title: str) -> Candidate | None:
            good = TestWiderTitles.GOOD
            return paper("W1", good).model_copy(update={"year": 1965}) if title == good else None

        def identified(self, doi: str) -> Candidate | None:
            return None

    def test_a_title_the_run_lacks_comes_from_another_index_and_downloads_there(self, tmp_path: Path) -> None:
        own = FakeSearch({"q": [paper("1")]})
        other = FakeSearch({}, {"Ragas": paper("W2", "Ragas")})
        wider = WiderTitles(own, (other,))
        assert wider.search("q", 5) == [paper("1")]  # keyword searches stay the run's own
        ragas = wider.titled("Ragas")
        assert ragas is not None and wider.titled("Unknown") is None
        wider.download(ragas, tmp_path / "r.pdf")
        assert other.downloaded == ["W2"] and own.downloaded == []

    def test_else_the_catalogue_record_with_the_open_pdfs_the_web_has(self) -> None:
        web = Answering({"/search": self.FOUND})
        wider = WiderTitles(FakeSearch({}), (), self.Catalogue(), web)
        good = wider.titled(self.GOOD)
        assert good is not None and (good.id, good.year) == ("W1", 1965)
        assert good.pdfs == (self.PDF,)  # a PDF that names the title; not an essay citing it, nor a page
        assert web.asked[0][1].model_dump()["query"] == f'"{self.GOOD}" pdf'

    def test_without_a_web_search_the_record_is_still_offered_for_the_user_to_fetch(self) -> None:
        good = WiderTitles(FakeSearch({}), (), self.Catalogue()).titled(self.GOOD)
        assert good is not None and good.pdfs == ()


class TestThreadExcerpt:
    FILLER = "Transformers are trained on large corpora of text with a next token objective.\n\n"
    ANSWER = "Inter-annotator agreement among labelers was 73 percent on held-out comparisons."
    THREAD = "How is annotation quality measured (agreement between labelers)?"

    def long(self) -> str:
        return self.FILLER * 300 + self.ANSWER + "\n\n" + self.FILLER * 300

    def test_an_answer_deep_in_a_long_source_is_read(self) -> None:
        text = self.long()
        assert self.ANSWER not in PaperFinder.readable(text)[: PaperFinder.EXCERPT]  # the old cut missed it
        excerpt = ThreadExcerpt(PaperFinder.EXCERPT).excerpt(text, [self.THREAD])
        assert self.ANSWER in excerpt
        assert excerpt.startswith(PaperFinder.readable(self.FILLER))
        assert len(excerpt) <= PaperFinder.EXCERPT

    def test_a_short_source_is_read_whole_and_no_threads_read_the_start(self) -> None:
        short = self.FILLER * 3
        assert ThreadExcerpt(12000).excerpt(short, [self.THREAD]) == PaperFinder.readable(short)
        assert ThreadExcerpt(500).excerpt(self.long(), []) == PaperFinder.readable(self.long())[:500]

    def test_each_open_thread_gets_its_passage(self) -> None:
        other = "Deduplication with MinHash removed near-duplicate documents from the corpus."
        text = (
            self.FILLER * 200 + self.ANSWER + "\n\n" + self.FILLER * 200 + other + "\n\n" + self.FILLER * 200
        )
        excerpt = ThreadExcerpt(8000).excerpt(text, [self.THREAD, "How is data deduplicated with MinHash?"])
        assert self.ANSWER in excerpt and other in excerpt


class TestWideSearch:
    PAGES = (
        b'{"results": [{"url": "https://a.org/1", "title": "Page one"},'
        b'{"url": "https://a.org/2", "title": "Page two"}]}'
    )

    def wide(self, *indexes: FakeSearch) -> WideSearch:
        class Canned(WideSearch):
            def post(self, path: str, body: BaseModel) -> bytes:
                return TestWideSearch.PAGES

        return Canned(OpenAlexSearch(), (), indexes)

    def test_each_query_finds_papers_and_pages_in_turn(self) -> None:
        found = self.wide(FakeSearch({"naps": [paper("W1")]})).search("naps", 8)
        assert [c.id for c in found] == ["W1", "web:https://a.org/1", "web:https://a.org/2"]

    def test_an_index_that_refuses_leaves_the_query_to_the_next_and_the_web(self) -> None:
        class Refusing(FakeSearch):
            def search(self, query: str, limit: int) -> list[Candidate]:
                raise OSError("429")

        found = self.wide(Refusing({}), FakeSearch({"naps": [paper("2001.1")]})).search("naps", 8)
        assert found[0].id == "2001.1" and len(found) == 3
        assert len(self.wide(Refusing({})).search("naps", 8)) == 2

    async def test_every_querys_best_comes_before_any_querys_second(self) -> None:
        find, _ = finder([], FakeSearch({"a": [paper("1"), paper("2")], "b": [paper("3")]}))
        assert [c.id for c in await find.ranked(["a", "b"])] == ["1", "3", "2"]

    def test_a_page_and_an_index_record_of_one_title_are_one_work(self) -> None:
        title = "The Accuracy of Floating Point Summation"
        page = paper("web:x", title).model_copy(update={"site": "x.org", "pdfs": ()})
        record = paper("W1", title.upper()).model_copy(update={"pdfs": ()})
        assert PaperFinder.same(page, record)
        assert not PaperFinder.same(page, page.model_copy(update={"id": "web:y"}))  # two pages
