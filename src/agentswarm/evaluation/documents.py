"""A document project from the user's own files (docs/design/documents.md, real use).

The user gives a list of documents and a goal ("summaries for managers and for engineers"). This converts each
file to text in a seed's `sources/` (PDF by pdftotext; Word, HTML, RTF and others by pandoc; text and Markdown
as they are), adds the document checker (citations name a source, one sentence per line, a length cap) and an
empty `sections/`, and writes a project file per audience: the same sources, its own goal. Running a project
drafts the brief and outline first (the briefer), pauses for the user to read and edit it, then writes, cites
and reviews. There are no hidden questions here: the user is the judge.
"""

import json
import math
import re
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

import yaml
from pydantic import BaseModel, ConfigDict

from agentswarm.core.config import ModelConfig, RetrievalConfig
from agentswarm.core.domain import Reference
from agentswarm.evaluation.papers import (
    ArxivSearch,
    Candidate,
    Catalogue,
    Found,
    Numbered,
    ReadingFolder,
    ThreadExcerpt,
    WebPage,
)
from agentswarm.evaluation.qasper import GuideImport


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceText:
    """A document's text, by its kind."""

    PLAIN: ClassVar[tuple[str, ...]] = (".txt", ".md", ".markdown")
    NAME: ClassVar[int] = 30  # characters of a file's name kept in its sources' names
    TIMEOUT_S = 120

    # each file's text by its path, size and change time: the studio's sources page re-read every PDF on every
    # view, about 2 seconds for 8 of them (2026-11-25: "it takes a long time from clicking")
    _converted: ClassVar[dict[tuple[Path, int, int], str]] = {}
    _converting: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def read(cls, path: Path) -> str:
        """The text, converted once per version of the file."""
        stat = path.stat()
        key = (path.resolve(), stat.st_size, stat.st_mtime_ns)
        with cls._converting:
            known = cls._converted.get(key)
        if known is not None:
            return known
        text = cls.convert(path)
        with cls._converting:
            cls._converted[key] = text
        return text

    @classmethod
    def convert(cls, path: Path) -> str:
        suffix = path.suffix.lower()
        if suffix in cls.PLAIN:
            return path.read_text(errors="replace")
        if suffix == ".pdf":
            return cls.pdf(path)
        else:  # Word, OpenDocument, HTML, RTF, EPUB: whatever pandoc reads
            command = ["pandoc", str(path), "-t", "plain", "--wrap=none"]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=cls.TIMEOUT_S, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SourceError(f"{path.name}: can't convert it ({command[0]}: {error})") from error
        if result.returncode != 0 or not result.stdout.strip():
            raise SourceError(f"{path.name}: {command[0]} gave no text ({result.stderr.strip()[:200]})")
        return result.stdout

    @classmethod
    def pdf(cls, path: Path) -> str:
        """The first page in layout mode, which keeps a title page's author line (plain mode dropped it from
        I-JEPA's, 2026-10-18), whitespace collapsed; the rest in plain mode, which reads columns in order."""
        first = cls.run(["pdftotext", "-l", "1", "-layout", "-enc", "UTF-8", str(path), "-"], path)
        # from the whole text: asked for page 2 on, pdftotext fails on a PDF of one page (a poster of the
        # human-AI guidelines, ai-products, 2026-12-24)
        rest = cls.run(["pdftotext", "-enc", "UTF-8", str(path), "-"], path, empty=True).partition("\f")[2]
        title_page = "\n".join(" ".join(line.split()) for line in first.splitlines())
        return f"{title_page}\f{rest}" if rest.strip() else title_page

    @classmethod
    def run(cls, command: list[str], path: Path, empty: bool = False) -> str:
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=cls.TIMEOUT_S, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SourceError(f"{path.name}: can't convert it ({command[0]}: {error})") from error
        if result.returncode != 0 or (not empty and not result.stdout.strip()):
            raise SourceError(f"{path.name}: {command[0]} gave no text ({result.stderr.strip()[:200]})")
        return result.stdout

    @staticmethod
    def slug(text: str, limit: int = 50) -> str:
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-") or "document"


class SourceParts:
    """A long document cut into parts of about `size` words, so a writer reads only the parts its section
    needs (2026-10-17: writers given three reports of 100,000 words ran out of steps before writing a line).
    A PDF is cut at page breaks and each page is marked, so a citation can name its page; other text at blank
    lines, and a paragraph too long for a part at the ends of its sentences: a PDF taken from the web comes as
    one line, and 58,000 words of it as a single part, of which the audit saw the first tenth and called the
    rest unsupported (ai-regulation-2, 2026-12-23). A document that fits in one part stays whole."""

    SIZE: ClassVar[int] = 4000
    SENTENCE: ClassVar[re.Pattern[str]] = re.compile(r"(?<=[.!?;:])\s+|\n")

    @classmethod
    def split(cls, name: str, title: str, text: str, size: int | None = None) -> list[tuple[str, str]]:
        """(name, file text) for each part."""
        size = size or cls.SIZE
        if len(text.split()) <= size:
            return [(name, f"# {title}\n\n{text.strip()}\n")]
        pages = text.split("\f")
        if len(pages) > 1:
            return cls.pages(name, title, pages, size)
        chunks: list[list[str]] = [[]]
        for paragraph in (piece for p in re.split(r"\n\s*\n", text) for piece in cls.pieces(p, size)):
            if chunks[-1] and sum(len(p.split()) for p in chunks[-1]) + len(paragraph.split()) > size:
                chunks.append([])
            chunks[-1].append(paragraph.strip())
        total = len(chunks)
        return [
            (f"{name}-{n:02d}", f"# {title}, part {n} of {total}\n\n" + "\n\n".join(c) + "\n")
            for n, c in enumerate(chunks, 1)
        ]

    @staticmethod
    def best(parts: Sequence[tuple[str, str]], wanted: str, most: int) -> list[str]:
        """The names of the parts that share the most of the rarest words of what is wanted, in the
        document's order: a book found for one section would otherwise reach its writer whole."""
        terms = ThreadExcerpt.terms(wanted)
        held = [terms & ThreadExcerpt.terms(text) for _, text in parts]
        rare = {t: math.log(1 + len(parts) / n) for t in terms if (n := sum(t in h for h in held))}
        ranked = sorted(range(len(parts)), key=lambda i: -sum(rare[t] for t in held[i]))
        return [parts[i][0] for i in sorted(ranked[:most])]

    @classmethod
    def pieces(cls, paragraph: str, size: int) -> list[str]:
        """A paragraph whole if it fits in a part, else cut at sentence ends (a run of words without any, at
        `size` words)."""
        if len(paragraph.split()) <= size:
            return [paragraph]
        pieces: list[list[str]] = [[]]
        for sentence in cls.SENTENCE.split(paragraph):
            words = sentence.split()
            for at in range(0, len(words), size):
                run = words[at : at + size]
                if pieces[-1] and len(pieces[-1]) + len(run) > size:
                    pieces.append([])
                pieces[-1].extend(run)
        return [" ".join(p) for p in pieces if p]

    @staticmethod
    def pages(name: str, title: str, pages: Sequence[str], size: int) -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        start, chunk, words = 1, list[str](), 0
        for number, page in enumerate(pages, 1):
            chunk.append(f"[page {number}]\n{page.strip()}")
            words += len(page.split())
            if words >= size or number == len(pages):
                body = "\n\n".join(chunk)
                parts.append((f"{name}-p{start:03d}", f"# {title}, pages {start}-{number}\n\n{body}\n"))
                start, chunk, words = number + 1, [], 0
        return parts


class SourceError(RuntimeError):
    """A document couldn't be turned into text."""


class DocumentSummary(Frozen):
    sources: tuple[str, ...]
    words: int  # all sources together
    projects: tuple[Path, ...]

    def render(self) -> str:
        lines = [f"{len(self.sources)} sources, {self.words:,} words: {', '.join(self.sources)}"]
        lines += [f"  project: {p}" for p in self.projects]
        return "\n".join(lines)


class DocumentImport:
    """The seed and a project file per audience."""

    # The project file written per audience: a str.format template (YAML braces doubled)
    PROJECT: ClassVar[Path] = Path(__file__).with_name("document_project.yaml")

    REVIEW = """\
review:
  model: gpt-sol
  referee: referee
  finding_referee: referee-fast
  perspectives: [{perspectives}]
  quiet_rounds: 1
"""

    def __init__(
        self,
        files: Sequence[Path],
        out: Path,
        goal: str,
        audiences: Sequence[str] = (),
        words: int = 3000,
        perspectives: Sequence[str] = ("facts", "coverage", "reader", "consistency"),  # none: no reviews
        approve: bool = True,  # pause after the brief for the user to read it
        budget: float = 2.0,  # the run's cap in dollars
        folder: str | None = None,  # the project's folder under `out`; default: the audience, or "document"
        project: str | None = None,  # the project's name (its board and its spend); default: docs-<folder>
        passages: RetrievalConfig
        | None = None,  # writers on passages (docs/design/rag.md step 4); None: whole
    ) -> None:
        self._files = tuple(files)
        self._out = out
        self._goal = goal
        self._audiences = tuple(audiences)
        self._words = words
        self._perspectives = tuple(perspectives)
        self._approve = approve
        self._budget = budget
        self._folder = folder
        self._project = project
        self._passages = passages

    class Blank(dict[str, str]):
        def __missing__(self, key: str) -> str:
            return "0"

    @classmethod
    def models(cls) -> dict[str, ModelConfig]:
        """The models a document project uses, from its template (the paper finder uses them before any
        project exists)."""
        config = yaml.safe_load(cls.PROJECT.read_text().format_map(cls.Blank(review="", passages="")))
        return {name: ModelConfig.model_validate(m) for name, m in config["models"].items()}

    @staticmethod
    def files(paths: Sequence[Path]) -> list[Path]:
        """The files given, a folder standing for the documents in it (the reading list `papers.md` aside)."""
        found: list[Path] = []
        for path in paths:
            if path.is_dir():
                found += sorted(
                    p
                    for p in path.iterdir()
                    if p.is_file()
                    and p.name not in (ReadingFolder.LISTING, ReadingFolder.RECORDS)
                    and not p.name.startswith(".")
                    and p.name != "README.md"
                )
            else:
                found.append(path)
        return found

    @staticmethod
    def record(path: Path, text: str) -> Candidate | None:
        """The paper's record, when `find-papers` found it (papers.json beside it)."""
        folder = ReadingFolder.load(path.parent)
        found = folder.match(path.name, text) if folder is not None else None
        return found.paper if found is not None else None

    ARXIV_FILE: ClassVar[re.Pattern[str]] = re.compile(
        r"^(\d{4}\.\d{4,5})(?:v\d+)?\.pdf$"
    )  # 2312.09979v2.pdf

    @classmethod
    def refresh(cls, folder: Path, arxiv: Numbered | None = None) -> ReadingFolder | None:
        """The folder's reading list brought up to date with the documents actually there; a paper the user
        added from arXiv under its own name (2312.09979v2.pdf) joins the list with arXiv's record, so it is
        shown and cited by its authors (2026-11-23: two papers dropped in the studio showed nowhere)."""
        listed = ReadingFolder.load(folder)
        if listed is None:
            return None
        files = [(p.name, cls.shown(p)) for p in cls.files([folder])]
        listed = listed.refreshed(files)
        held = {f.file for f in listed.papers if f.file is not None}
        known = {f.paper.id for f in listed.papers}
        added: list[Found] = []
        for name, _ in files:
            number = cls.ARXIV_FILE.match(name)
            if name in held or number is None or number.group(1) in known:
                continue
            try:
                paper = (arxiv or ArxivSearch()).numbered(number.group(1))
            except (OSError, ValueError):
                continue  # tried again the next time the list is shown
            if paper is not None:
                added.append(Found(paper=paper, why="Added by the user.", covers="", file=name))
        if added:
            listed = listed.model_copy(update={"papers": (*listed.papers, *added)})
        listed.save(folder)
        return listed

    @staticmethod
    def shown(path: Path) -> str:
        """A document's text for finding its record, empty when it can't be read: every studio page lists the
        sources, and one unreadable file took them all down (ai-products, 2026-12-24). Writing says so."""
        try:
            return SourceText.read(path)
        except SourceError:
            return ""

    @classmethod
    def recorded(cls, folder: Path) -> tuple[Reference, ...]:
        """The references of the folder's papers, from its reading list, by the names `write` gives their
        texts; two files with one name are left out, since the list can't tell which is which. A web source
        whose title is none is under its text's own, in runs from before that was looked for too."""
        listed = ReadingFolder.load(folder)
        named = [
            (SourceText.slug(Path(f.file).stem, SourceText.NAME), cls.titled(f.paper, folder / f.file))
            for f in (listed.papers if listed is not None else ())
            if f.file is not None
        ]
        names = [name for name, _ in named]
        return tuple(paper.reference(name) for name, paper in named if names.count(name) == 1)

    @staticmethod
    def titled(paper: Candidate, file: Path) -> Candidate:
        """A web source under its own title: the one the search gave, which its file opens with, where its
        record's is none; else its text's."""
        if file.suffix != ".txt" or not file.is_file():
            return paper
        top, _, text = file.read_text().partition("\n\n")
        given = Candidate.web_title(top.partition("\n")[0])
        if not WebPage.proper(paper.title) and WebPage.proper(given):
            paper = paper.model_copy(update={"title": given})
        return WebPage.retitled(paper, text)

    @classmethod
    def credit(cls, folder: Path, catalogue: Catalogue) -> None:
        """The records of the folder's web sources put right: their own titles, and for a paper cited as its
        site the people the catalogue names (`WebPage.credited`). Used by the pipeline's stages before they
        put the document together."""
        listed = ReadingFolder.load(folder)
        if listed is None:
            return
        page = WebPage(catalogue)
        papers: list[Found] = []
        for f in listed.papers:
            file = folder / f.file if f.file is not None else None
            if file is not None and file.suffix == ".txt" and file.is_file():
                text = file.read_text().partition("\n\n")[2]
                f = f.model_copy(update={"paper": page.credited(cls.titled(f.paper, file), text)})
            papers.append(f)
        listed.model_copy(update={"papers": tuple(papers)}).save(folder)

    @classmethod
    def unlisted(cls, folder: Path) -> tuple[str, ...]:
        """The folder's documents no paper of its reading list holds: the user's own, shown by name."""
        listed = ReadingFolder.load(folder)
        held = {f.file for f in listed.papers if f.file is not None} if listed is not None else set[str]()
        return tuple(p.name for p in cls.files([folder]) if p.name not in held)

    def write(self) -> DocumentSummary:
        texts: dict[str, str] = {}
        known: list[Reference] = []
        for path in self._files:
            name = SourceText.slug(path.stem, SourceText.NAME)
            while any(n == name or n.startswith(f"{name}-") for n in texts):
                name += "-2"
            text = SourceText.read(path)
            texts.update(SourceParts.split(name, path.stem, text))
            record = self.record(path, text)
            if record is not None:
                known.append(record.reference(name))
        projects: list[Path] = []
        for audience in self._audiences or ("",):
            folder = self._out / (self._folder or (SourceText.slug(audience) if audience else "document"))
            seed = folder / "seed"
            for sub in ("sources", "sections", "tools"):
                (seed / sub).mkdir(parents=True, exist_ok=True)
            for name, text in texts.items():
                (seed / "sources" / f"{name}.md").write_text(text)
            (seed / "sections" / ".gitkeep").write_text("")
            if known:  # the briefer's references give way to these (Briefer.REFERENCES)
                (seed / "docs").mkdir(exist_ok=True)
                (seed / "docs" / "references.json").write_text(
                    json.dumps([r.model_dump() for r in known], indent=1) + "\n"
                )
            (seed / "tools" / "check_doc.py").write_text(
                GuideImport.CHECK.format(words=self._words, limit=round(self._words * GuideImport.SLACK))
            )
            goal = f"{self._goal} For this audience: {audience}." if audience else self._goal
            config = folder / "project.yaml"
            config.write_text(
                self.PROJECT.read_text().format(
                    heading=goal.splitlines()[0],
                    goal=json.dumps(goal),  # a JSON string is a YAML string: any text, its lines included
                    north_star=json.dumps(goal),
                    config=config,
                    root=Path("~/agentswarm-runs") / f"docs-{folder.name}",
                    project=self._project or f"docs-{folder.name}",
                    example=next(iter(texts), "name"),
                    words=self._words,
                    approve="true" if self._approve else "false",
                    review=self.REVIEW.format(perspectives=", ".join(self._perspectives))
                    if self._perspectives
                    else "",
                    budget=self._budget,
                    passages=f"    retrieval: {self._passages.model_dump_json()}\n" if self._passages else "",
                )
            )
            projects.append(config)
        return DocumentSummary(
            sources=tuple(texts), words=sum(len(t.split()) for t in texts.values()), projects=tuple(projects)
        )


class DocumentAssembly:
    """A finished document as one Markdown file: its title from the brief, every section in order, and
    numbered references: each source a footnote [^n], numbered in the order the text first cites it, its
    entry the bibliography's (authors, year, title, venue) and the pages cited. A page shows [n] linking to
    the entry and a way back (the user, 2026-11-13: "shorten them to just be the ref number"). Without
    references from the briefer, an entry is the source's name and heading."""

    CITATION: ClassVar[re.Pattern[str]] = re.compile(r" ?\[@([^\],\s]+)(?:,\s*page\s+(\d+))?[^\]]*\]")
    REFERENCES = "docs/references.json"

    @staticmethod
    def once(markers: re.Match[str]) -> str:
        """A run of citation markers as footnotes, each source once, in the order first cited."""
        numbers = dict.fromkeys(re.findall(r"@@CITE(\d+)@@", markers.group(0)))
        return "".join(f"[^{n}]" for n in numbers)

    @classmethod
    def write(cls, level: Path, out: Path, records: Sequence[Reference] = ()) -> Path | None:
        """`level` is a level's plain folder (levels/<level>/ under the root); None when no section exists.
        `records`: the sources' records as they are now, over the level's copy of them from the start: a
        record corrected during the run reaches the page (ai-products, 2026-12-24)."""
        sections = sorted((level / "sections").glob("*.md"))
        if not sections:
            return None
        title = cls.title(level / "docs" / "brief.md")
        body = "\n\n".join(p.read_text().strip() for p in sections)
        now = {r.document: r for r in records}
        references = [now.get(r.document, r) for r in cls.references(level / cls.REFERENCES)]
        numbers: dict[str, int] = {}  # a source's key: its reference's document, or the part's name
        entries: dict[str, str] = {}
        pages: dict[str, list[int]] = {}
        works: dict[tuple[str, str, str], str] = {}  # a work's title, authors and year: its first copy's key

        def key_of(part: str) -> tuple[str, str]:
            if references:
                reference = cls.owner(part, references)
                if reference is not None:
                    return reference.document, cls.entry(reference)
            return part, f"`{part}`: {cls.heading(level / 'sources' / f'{part}.md')}"

        def copied(part: str, key: str) -> str:
            """The first cited copy of the same work: a paper found at two addresses was listed twice
            (self-driving-future, 2026-12-26)."""
            reference = cls.owner(part, references)
            if reference is None or not reference.title:
                return key
            work = (ReadingFolder.letters(reference.title), reference.authors, reference.year)
            return works.setdefault(work, key)

        def cited(match: re.Match[str]) -> str:
            own, entry = key_of(match.group(1))
            key = copied(match.group(1), own)
            numbers.setdefault(key, len(numbers) + 1)
            entries.setdefault(key, entry)
            if match.group(2) and key == own:  # another copy may have other page numbers
                pages.setdefault(key, []).append(int(match.group(2)))
            return f"@@CITE{numbers[key]}@@"

        body = cls.CITATION.sub(cited, body)
        # one marker per source in a sentence: [@a, page 3] [@b] [@a, page 5] is [^1][^2], each once in its
        # order (moe-systems-2 showed "[^2][^3][^2][^3]": only neighbours were merged)
        body = re.sub(r"(?:@@CITE\d+@@)+", cls.once, body)
        notes: list[str] = []
        for key, number in sorted(numbers.items(), key=lambda kv: kv[1]):
            cited_pages = sorted(set(pages.get(key, [])))
            where = (
                f" Cited at page{'s' if len(cited_pages) > 1 else ''} {', '.join(map(str, cited_pages))}."
                if cited_pages
                else ""
            )
            notes.append(f"[^{number}]: {entries[key]}{where}")
        tail = "## References\n\n" + "\n".join(notes) + "\n" if notes else ""
        out.write_text(f"{title}\n\n{body}\n\n{tail}")
        return out

    @staticmethod
    def entry(r: Reference) -> str:
        return (
            f"{r.authors} ({r.year}). "
            + (f"[*{r.title}*]({r.url})." if r.url else f"*{r.title}*.")
            + (f" {r.venue}." if r.venue and r.venue != r.authors else "")
        )

    @staticmethod
    def title(brief: Path) -> str:
        if brief.is_file():
            for line in brief.read_text().splitlines():
                if line.startswith("# "):
                    return "# " + line.removeprefix("# ").removeprefix("The brief: ")
        return "# The document"

    @staticmethod
    def heading(source: Path) -> str:
        return source.read_text().split("\n", 1)[0].lstrip("# ") if source.is_file() else "(not found)"

    @staticmethod
    def references(path: Path) -> list[Reference]:
        if not path.is_file():
            return []
        return [Reference.model_validate(r) for r in json.loads(path.read_text())]

    @staticmethod
    def owner(part: str, references: Sequence[Reference]) -> Reference | None:
        """The reference whose document the part belongs to: the longest name it starts with. A briefer may
        name the document by its whole file name, where the parts carry it cut to SourceText.NAME characters
        (2026-10-19: 32 citations of bricken-2023-towards-monosemanticity were left unrendered)."""
        owners = [
            (len(name), name == r.document, r)
            for r in references
            for name in {r.document, SourceText.slug(r.document, SourceText.NAME)}
            if part == name or part.startswith(f"{name}-")
        ]
        # the longest name; at equal length, the reference that names the document as it is over one that
        # matches only once tidied (the briefer's "splunk-com-advanced-chunking_t" took the record's place,
        # and cited the page with no year or link, 2026-11-25)
        best = max(owners, key=lambda o: (o[0], o[1]), default=None)
        return best[2] if best is not None else None
