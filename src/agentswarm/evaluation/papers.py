"""Papers for a topic, found on arXiv or OpenAlex, for `agentswarm learn` (the user, 2026-10-18: "ask for a
topic and you come up with documents"; then: arXiv is narrow, mainly machine learning, so OpenAlex for all).

A model turns the topic into a few search queries; plain code runs them against the search service and gathers
the candidates (title, authors, year, abstract); the model picks the few that together teach the topic, each
with a line on why; plain code downloads their PDFs into a folder with a reading list. The papers are real
because they come from the search, never from the model's memory (which invents some). The user reads the list
and adds, removes or swaps PDFs before paying for the tutorial. Paywalled papers are out of reach (OpenAlex
keeps only works with an open PDF); those the user adds by hand.
"""

import asyncio
import contextlib
import html
import itertools
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from agentswarm.core.domain import Reference
from agentswarm.llm.workers import Worker
from agentswarm.retrieval.passages import Chunker


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Standing(StrEnum):
    """What kind of publisher a web source has: how far a reader may trust it, and for what (RESEARCH.md
    section 15: deep research agents' citations often rest on weak sites)."""

    OFFICIAL = "official"  # the body that runs or decides the thing: a city, its transit operator, a museum
    INSTITUTIONAL = "institutional"  # a university, UNESCO, a public agency writing about it
    SCHOLARLY = "scholarly"  # a paper or a scholarly book
    REFERENCE = "reference"  # an encyclopedia
    PRESS = "press"  # a newspaper or magazine with editors
    GUIDE = "guide"  # an established travel or how-to publisher
    COMMERCIAL = "commercial"  # a seller of tickets, tours or rooms
    BLOG = "blog"  # one person's site


class Candidate(Frozen):
    id: str  # the service's: arXiv's without the version (2305.20050), OpenAlex's work id (W2086162146)
    title: str
    authors: tuple[str, ...]
    year: int  # of its first version: a later version's PDF carries a later date (DeepSeek-R1 read as 2026)
    abstract: str
    venue: str = ""  # the journal or "arXiv preprint 2305.20050"
    cited: int | None = None  # times cited, where the service counts it (OpenAlex)
    pdfs: tuple[str, ...] = ()  # where its PDF may be, the likeliest to let a program download it first
    page: str = ""  # its landing page (the DOI), for a person to fetch it from
    free: str = ""  # where it is free to read, if the service knows (a PubMed Central page, say)
    access: str = ""  # how it is open: green (a repository copy), gold, hybrid, bronze (the publisher's whim)
    site: str = ""  # a web source's publisher (Wikipedia, UNESCO): its author and its in-text name
    kind: str = "pdf"  # its file's extension: pdf, txt (Wikipedia's text), html (a web page)
    standing: Standing | None = None  # a web source's kind of publisher, as the picker judged it
    # a web source's author when it is a body, not people ("The SGLang Team", "NVIDIA Technical Blog",
    # "deepseek-ai"): cited as it is, before its site's address (moe-serving, 2026-11-23: "lmsys.org")
    organisation: str = ""

    LISTED: ClassVar[int] = 10  # authors named in a reference before "et al."
    NAME: ClassVar[int] = 70  # characters of a file name, about

    @property
    def download_name(self) -> str:
        """The name a file gets when this program downloads it, readable (stickgold-2005-sleep-dependent-
        memory-consolidation.pdf). Only for files the program writes itself: a name is never shown or
        matched before its file exists (the user, 2026-11-01: made-up names lead to broken links)."""
        first = self.site or (self.surname(self.people()[0]) if self.authors else "anonymous")
        named = f"{first} {self.title}" if self.site else f"{first} {self.year} {self.title}"
        plain = unicodedata.normalize("NFKD", named).encode("ascii", "ignore")
        words = re.findall(r"[a-z0-9]+", plain.decode().lower())
        kept: list[str] = []
        for word in words:  # whole words, to about 70 characters
            if kept and len("-".join([*kept, word])) > self.NAME:
                break
            kept.append(word)
        return "-".join(kept) + f".{self.kind}"

    def reference(self, document: str) -> Reference:
        """The paper as a bibliography gives it, from the service's record rather than a model's reading."""
        if self.site:  # a web page: its authors if it names them, else its publisher; "(Wikipedia: Murano)"
            return Reference(
                document=document,
                authors=self.listed()
                if self.people() and self.people() != [self.site]
                else self.organisation or self.site,
                title=self.title,
                year=str(self.year) if self.year else "n.d.",  # a page with no date says so
                venue=self.venue or (f"{self.site} ({self.standing})" if self.standing else self.site),
                short=self.web_short(self.site, self.title),
                url=self.page,
            )
        surnames = [self.surname(a) for a in self.people()] or ["Anonymous"]
        authors = self.listed()
        if len(surnames) == 1:
            short = f"{surnames[0]}, {self.year}"
        elif len(surnames) == 2:
            short = f"{surnames[0]} and {surnames[1]}, {self.year}"
        else:
            short = f"{surnames[0]} et al., {self.year}"
        return Reference(
            document=document,
            authors=authors,
            title=self.title,
            year=str(self.year),
            venue=self.venue,
            short=short,
            url=self.page if not self.venue.startswith("arXiv") else "",
        )

    def listed(self) -> str:
        """The authors as a bibliography lists them: "Assran, M., Duval, Q., ..., et al." after ten."""
        people = self.people()
        listed = ", ".join(self.initialled(a) for a in people[: self.LISTED])
        return listed + (", et al." if len(people) > self.LISTED else "")

    def people(self) -> list[str]:
        """The authors one name each: a web page may give them all as one ("Ryan Bogan, Martin Gaievski,
        Minal Shah, Fanit Kolchina", cited as "Kolchina, R. B. M. G. M. S. F.", retrieval-done-well,
        2026-11-25). Split only where every part is a whole name, so "Bogan, Ryan" stays one, and never
        inside a body's name: "National Institute of Standards and Technology (U.S.)" was cited as
        "Standards, N. I. o., (U.S.), T." (ai-regulation-2, 2026-12-24). A note in brackets after a name is
        left out. A list with the surnames first is turned round."""
        people: list[str] = []
        for named in (n for author in self.authors for n in self.turned(author)):
            author = self.BRACKETED.sub("", named) or named
            if self.body(author) and "," not in author:
                people.append(author)
                continue
            parts = [p.strip() for p in re.split(r",|\s+and\s+|\s*&\s*", author) if p.strip()]
            whole = len(parts) > 1 and all(len(p.split()) >= 2 for p in parts)
            people.extend(parts if whole else [author])
        return list(dict.fromkeys(people))  # a page named one author twice (lora-qlora)

    @staticmethod
    def turned(author: str) -> list[str]:
        """The people of a list that gives surnames first, each as "Danjue Chen": RePEc's "Chen, Danjue &
        Ahn, Soyoung & Noyce, David A." was cited as "David, C. D. &. A. S. &. N." (self-driving-future,
        2026-12-26). Anything else as it is."""
        parts = [[w.strip() for w in p.split(",")] for p in re.split(r"\s+&\s+|\s*;\s*", author.strip(" ;"))]
        if len(parts) < 2 or any(len(p) != 2 or not all(p) for p in parts):
            return [author]
        return [f"{given} {surname}" for surname, given in parts]

    SHORT_WORDS: ClassVar[int] = 4  # words of a web page's title in its in-text citation
    LABEL_WORDS: ClassVar[int] = 4  # words of a site's label after a title: " - Informatics Homepages Server"
    SEPARATOR: ClassVar[re.Pattern[str]] = re.compile(r"\s+[|\u2013\u2014-]\s+")
    # a publisher's longer label naming its venue: " | Proceedings of the SC '25 Workshops ..." (dl.acm.org)
    VENUE_LABEL: ClassVar[re.Pattern[str]] = re.compile(r"(?:Proceedings|Journal|Transactions)\b", re.I)

    @classmethod
    def web_title(cls, title: str) -> str:
        """A search result's title without what the site adds to it: leading tags ("[PDF] ...") and a short
        trailing label of the site (" - SciSpace", " | Intercom Help"). The references showed both
        (principia-to-lean, 2026-11-22). A cut title keeps its ellipsis: it is all the search gave."""
        own = " ".join(title.split())
        own = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", own) or own
        own = re.sub(r"^Paper page - ", "", own) or own  # Hugging Face's page of a paper
        # a wiki's page by its revision: "v2 - Gradient checkpointing" was listed as "v2" (checkpointing)
        own = re.sub(r"^v\d[\d.]*\s+[|\u2013\u2014-]\s+", "", own) or own
        own = re.sub(r"^GitHub - [\w.-]+/[\w.-]+:\s*", "", own) or own  # a repository's page (moe-systems-4)
        separators = list(cls.SEPARATOR.finditer(own))
        label = own[separators[-1].end() :] if separators else ""
        if separators and (len(label.split()) <= cls.LABEL_WORDS or cls.VENUE_LABEL.match(label)):
            own = own[: separators[-1].start()]
        # " | Google Search Central | Documentation": the site's sections, each a label (seo-small-sites)
        while len(parts := own.rsplit(" | ", 1)) == 2 and len(parts[1].split()) <= cls.LABEL_WORDS:
            own = parts[0]
        return own.strip() or title

    CUT: ClassVar[re.Pattern[str]] = re.compile(r"\s*(?:\.\.\.|\u2026)$")

    @classmethod
    def web_short(cls, site: str, title: str) -> str:
        """A web page's in-text citation: its site and the start of its title, "(klarna.com: Klarna AI
        assistant handles two-thirds…)". The whole title after every sentence buried a blog post in citations
        (2026-11-13); the site alone can't tell two pages of one site apart. A trailing " | Site" or " - Site"
        is the page's own label for its site, and is left out."""
        own = re.split(r"\s+[|\u2013\u2014-]\s+", title)[0].strip().strip("\"'\u201c\u201d")
        own = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", own) or title  # "[2302.06590] ...", "[PDF] ...": no tags
        words = own.split()
        cut = len(words) > cls.SHORT_WORDS  # a cut title ends in "…", without the punctuation it was cut at
        start = " ".join(words[: cls.SHORT_WORDS]).rstrip(",:;.-") + ("\u2026" if cut else "")
        return f"{site}: {start}"

    SUFFIXES: ClassVar[frozenset[str]] = frozenset({"jr", "sr", "ii", "iii", "iv"})

    @classmethod
    def names(cls, author: str) -> list[str]:
        """The name's words, without a stray initial after the surname: OpenAlex gave "Jan Born A" for Jan
        Born, and the document cited "Gais and A, 2004" (2026-11-01). Nor a "Jr." after it: Philip Koopman
        was "Jr., P. J. K." (self-driving-cars, 2026-12-26)."""
        names = author.split()
        while len(names) > 2 and names[-1].rstrip(".").lower() in cls.SUFFIXES:
            names.pop()
        if len(names) > 2 and len(names[-1].rstrip(".")) == 1:
            return names[:-1]
        return names

    # words that belong to the surname after them: "Leonardo de Moura" is "de Moura, L." (principia-to-lean)
    PARTICLES: ClassVar[frozenset[str]] = frozenset(
        {"de", "da", "di", "du", "van", "von", "der", "den", "le"}
    )

    @classmethod
    def split(cls, author: str) -> tuple[list[str], str]:
        """The given names and the surname, its particles with it."""
        names = cls.names(author)
        if not names or cls.body(author):  # a body's name is whole: "GLM-4.5 Team", not "Team"
            return [], author
        start = len(names) - 1
        while start > 1 and names[start - 1].lower() in cls.PARTICLES:
            start -= 1
        return names[:start], " ".join(names[start:])

    @classmethod
    def surname(cls, author: str) -> str:
        return cls.split(author)[1]

    # the last word of a body's name, not a person's: "SurfSense Team" isn't "Team, S." (2026-11-25)
    BODIES: ClassVar[frozenset[str]] = frozenset(
        {"team", "group", "lab", "labs", "staff", "editors", "contributors", "inc.", "inc", "ltd"}
    )
    # words anywhere in a name that make it a body's: "European Commission", "Office of the President"
    BODY_WORDS: ClassVar[frozenset[str]] = frozenset(
        [
            "of",
            "for",
            "administration",
            "agency",
            "association",
            "bureau",
            "center",
            "centre",
            "commission",
            "committee",
            "corporation",
            "council",
            "department",
            "foundation",
            "institute",
            "laboratory",
            "library",
            "ministry",
            "office",
            "organisation",
            "organization",
            "society",
            "university",
        ]
    )
    BRACKETED: ClassVar[re.Pattern[str]] = re.compile(r"\s*\([^()]*\)$")

    @classmethod
    def body(cls, author: str) -> bool:
        """Whether the name is a body's (an institute, an office, a team), not a person's."""
        words = author.lower().split()
        if len(words) < 2:
            return False
        named = {w.strip(".,()") for w in words}
        return words[0] == "the" or words[-1] in cls.BODIES or bool(named & cls.BODY_WORDS)

    @classmethod
    def initialled(cls, author: str) -> str:
        """ "Daya Guo" as "Guo, D."; a single name (an organisation, "DeepSeek-AI") or a body ("The SGLang
        Team") as it is."""
        given, surname = cls.split(author)
        if not given:
            return author
        return f"{surname}, " + " ".join(f"{n[0]}." for n in given)


class PaperSearch(Protocol):
    def search(self, query: str, limit: int) -> list[Candidate]: ...

    def titled(self, title: str) -> Candidate | None:
        """The paper with this title, if the service has it."""
        ...

    def download(self, paper: Candidate, path: Path) -> None:
        """Its PDF, or OSError."""
        ...

    def described(self, paper: Candidate) -> Candidate:
        """Its record with what the source says about itself (a web page's authors, year and title)."""
        ...


class Numbered(Protocol):
    def numbered(self, id: str) -> Candidate | None:
        """The paper with this arXiv id, or None."""
        ...


class Catalogue(Protocol):
    def catalogued(self, title: str) -> Candidate | None:
        """The scholarly work with exactly this title, open or not: its authors, year and venue."""
        ...

    def identified(self, doi: str) -> Candidate | None:
        """The scholarly work with this DOI, open or not."""
        ...


class Fetching:
    """HTTP for a search service: a user agent, a timeout and a pause after each request."""

    AGENT = "agentswarm-learn/0.1 (paper search for a tutorial)"
    TIMEOUT_S = 60
    PAUSE_S = 1.0

    def fetch(self, url: str) -> bytes:
        request = urllib.request.Request(url, headers=self.headers(url))
        with urllib.request.urlopen(request, timeout=self.TIMEOUT_S) as response:
            data: bytes = response.read()
        time.sleep(self.PAUSE_S)
        return data

    def headers(self, url: str) -> dict[str, str]:
        return {"User-Agent": self.AGENT}

    def download(self, paper: Candidate, path: Path) -> None:
        """The first of its PDF links that gives a PDF (2026-10-18: publishers refused 7 of 8 links on
        sleep and memory, with 403s or a bot check; repositories often serve the same paper)."""
        for url in paper.pdfs:
            try:
                data = self.fetch(url)
            except OSError:
                continue
            if data.startswith(b"%PDF"):  # not a publisher's landing page or a bot check
                path.write_bytes(data)
                return
        raise OSError(f"no PDF of {paper.id} could be downloaded")

    def described(self, paper: Candidate) -> Candidate:
        return paper  # a catalogue's record (arXiv, OpenAlex, Wikipedia) is already the source's own

    @staticmethod
    def words(title: str) -> list[str]:
        return re.findall(r"[a-z0-9]+", title.lower())


class ArxivSearch(Fetching):
    """arXiv's public API (export.arxiv.org): no key; it asks for a pause of 3 seconds between requests."""

    API = "https://export.arxiv.org/api/query"
    PDF = "https://arxiv.org/pdf/{id}"
    ATOM: ClassVar[dict[str, str]] = {"a": "http://www.w3.org/2005/Atom"}
    PAUSE_S = 3.0

    def search(self, query: str, limit: int) -> list[Candidate]:
        terms = " AND ".join(f"all:{word}" for word in re.findall(r"[\w-]+", query))
        url = (
            self.API
            + "?"
            + urllib.parse.urlencode(
                {"search_query": terms, "start": 0, "max_results": limit, "sortBy": "relevance"}
            )
        )
        return self.parse(self.fetch(url))

    def titled(self, title: str) -> Candidate | None:
        terms = 'ti:"{}"'.format(
            title.replace('"', " ")
        )  # word by word, arXiv drops short words and finds none
        url = self.API + "?" + urllib.parse.urlencode({"search_query": terms, "start": 0, "max_results": 5})
        wanted = self.words(title)
        return next((c for c in self.parse(self.fetch(url)) if self.words(c.title) == wanted), None)

    def numbered(self, id: str) -> Candidate | None:
        """The paper with this arXiv id (2312.09979), as arXiv lists it."""
        url = self.API + "?" + urllib.parse.urlencode({"id_list": id, "max_results": 1})
        return next(iter(self.parse(self.fetch(url))), None)

    @classmethod
    def parse(cls, feed: bytes) -> list[Candidate]:
        found: list[Candidate] = []
        for entry in ElementTree.fromstring(feed).findall("a:entry", cls.ATOM):
            link = entry.findtext("a:id", "", cls.ATOM)
            match = re.search(r"abs/([^v]+?)(?:v\d+)?$", link)
            if match is None:
                continue
            found.append(
                Candidate(
                    id=match.group(1),
                    venue=f"arXiv preprint {match.group(1)}",
                    pdfs=(cls.PDF.format(id=match.group(1)),),
                    title=" ".join(entry.findtext("a:title", "", cls.ATOM).split()),
                    authors=cls.joined(
                        [
                            name
                            for a in entry.findall("a:author", cls.ATOM)
                            if (name := cls.author(a.findtext("a:name", "", cls.ATOM)))
                        ]
                    ),
                    year=int(entry.findtext("a:published", "0000", cls.ATOM)[:4]),
                    abstract=" ".join(entry.findtext("a:summary", "", cls.ATOM).split()),
                )
            )
        return found

    @staticmethod
    def joined(names: list[str]) -> tuple[str, ...]:
        """One person arXiv split in two: V-JEPA 2 (2506.09985) lists "Mojtaba" and "Komeili" as two, cited
        as "Mojtaba, Komeili" (every-swirl, 2026-12-10). Two one-word names in a row are one name."""
        people: list[str] = []
        for name in names:
            if people and " " not in name and " " not in people[-1] and not people[-1].endswith("."):
                people[-1] = f"{people[-1]} {name}"
            else:
                people.append(name)
        return tuple(people)

    @staticmethod
    def author(name: str) -> str:
        """An author's name as arXiv should have given it: its record of GLM-4.5 (2508.06471) lists "GLM-4. 5
        Team" and ":" as authors, and the reference read "GLM-4. 5 Team, :, Zeng, A., ..."
        (local-coding-models, 2026-11-27). A version's split number is closed up; an entry without a letter
        is no name (empty, so it is left out)."""
        name = re.sub(r"(\d)\.\s+(\d)", r"\1.\2", " ".join(name.split()))
        return name if re.search(r"[^\W\d_]", name) else ""


class OpenAlexSearch(Fetching):
    """OpenAlex (api.openalex.org): every field, about 250 million works, no key needed (without one, a small
    free daily allowance shared by the network's address; a search costs it about $0.001). Open-access works
    only, so a person can fetch what a program may not."""

    API = "https://api.openalex.org/works"
    FIELDS = (
        "id,title,publication_year,authorships,abstract_inverted_index,best_oa_location,primary_location,"
        "cited_by_count,locations,doi,open_access"
    )

    def search(self, query: str, limit: int) -> list[Candidate]:
        words = " ".join(re.findall(r"[\w-]+", query))
        return self.works(f"title_and_abstract.search:{words},is_oa:true", limit * 3)[:limit]

    def titled(self, title: str) -> Candidate | None:
        wanted = self.words(title)
        found = self.works(f"title.search:{' '.join(wanted)},is_oa:true", 5)
        return next((c for c in found if self.words(c.title) == wanted), None)

    def catalogued(self, title: str) -> Candidate | None:
        """A paper saved from a proceedings site or a personal page names no authors (DeepSpeed-MoE was cited
        as "proceedings.mlr.press", Wadler's as "homepages.inf.ed.ac.uk"): the catalogue does. Open or not,
        and only when the words of the title are the same; a record that names people before one that
        doesn't (Higham's book came as by nobody, numerical-computing, 2026-12-25). A title the search cut
        ("The Uneven Impact of Generative AI on Entrepreneurial ...") is the one work's that begins so."""
        cut = Candidate.CUT.search(title) is not None
        wanted = self.words(Candidate.CUT.sub("", title))
        if len(wanted) < (self.CUT_WORDS if cut else 3):  # too short a title matches the wrong work
            return None
        found = self.works(f"title.search:{' '.join(wanted)}", 10)
        same = [c for c in found if self.words(c.title)[: len(wanted) if cut else None] == wanted]
        if len({tuple(self.words(c.title)) for c in same}) > 1:  # a cut title that several works begin with
            return None
        # of the same year: a review of the book has its title, and its reviewer among its authors
        named = (c for c in same if c.authors and c.year == same[0].year)
        return next(named, same[0] if same else None)

    CUT_WORDS: ClassVar[int] = 5  # words of a cut title that are enough to know its work by

    def identified(self, doi: str) -> Candidate | None:
        return next(iter(self.works(f"doi:{doi}", 1)), None)

    # without a key, all programs on the network's address share $0.10 a day, about 100 title searches; when
    # it is spent the index refuses, and papers lose their authors (2026-12-25). A free key has its own $1
    KEY: ClassVar[str] = "OPENALEX_API_KEY"

    def headers(self, url: str) -> dict[str, str]:
        """The key goes to the index alone, never to a site a PDF is downloaded from."""
        key = os.environ.get(self.KEY) if url.startswith(self.API + "?") else None
        return super().headers(url) | ({"Authorization": f"Bearer {key}"} if key else {})

    def works(self, filter: str, limit: int) -> list[Candidate]:
        query = {"filter": filter, "per-page": min(limit, 50), "select": self.FIELDS}
        return self.parse(self.fetch(self.API + "?" + urllib.parse.urlencode(query)))

    @classmethod
    def parse(cls, page: bytes) -> list[Candidate]:
        found: list[Candidate] = []
        for work in OpenAlexPage.model_validate_json(page).results:
            pdfs = cls.links(work)
            if not work.title or work.publication_year is None:
                continue
            source = work.primary_location.source if work.primary_location is not None else None
            found.append(
                Candidate(
                    id=work.id.rsplit("/", 1)[-1],
                    title=" ".join(work.title.split()),
                    authors=tuple(a.author.display_name for a in work.authorships if a.author.display_name),
                    year=work.publication_year,
                    abstract=cls.abstract(work.abstract_inverted_index or {}),
                    venue=source.display_name if source is not None and source.display_name else "",
                    cited=work.cited_by_count,
                    pdfs=pdfs,
                    page=work.doi or "",
                    free=(work.open_access.oa_url or "") if work.open_access is not None else "",
                    access=(work.open_access.oa_status or "") if work.open_access is not None else "",
                )
            )
        return found

    @staticmethod
    def links(work: "OpenAlexWork") -> tuple[str, ...]:
        """Every open PDF link of a work, repositories (PubMed Central, arXiv, a university's) before
        journals, which more often refuse a program."""
        places = [work.best_oa_location, *work.locations]
        ranked = sorted(
            (p for p in places if p is not None and p.pdf_url),
            key=lambda p: p.source is None or p.source.type != "repository",
        )
        return tuple(dict.fromkeys(p.pdf_url for p in ranked if p.pdf_url))

    @staticmethod
    def abstract(index: dict[str, list[int]]) -> str:
        """OpenAlex gives an abstract as each word's positions."""
        placed = sorted((at, word) for word, positions in index.items() for at in positions)
        return " ".join(word for _, word in placed)


class OpenAlexAuthor(BaseModel):
    display_name: str | None = None


class OpenAlexAuthorship(BaseModel):
    author: OpenAlexAuthor


class OpenAlexSource(BaseModel):
    display_name: str | None = None
    type: str | None = None  # journal, repository, ...


class OpenAlexLocation(BaseModel):
    pdf_url: str | None = None
    source: OpenAlexSource | None = None


class OpenAlexAccess(BaseModel):
    oa_status: str | None = None
    oa_url: str | None = None


class OpenAlexWork(BaseModel):
    id: str
    title: str | None = None
    publication_year: int | None = None
    authorships: list[OpenAlexAuthorship] = []
    abstract_inverted_index: dict[str, list[int]] | None = None
    best_oa_location: OpenAlexLocation | None = None
    primary_location: OpenAlexLocation | None = None
    cited_by_count: int | None = None
    doi: str | None = None
    open_access: OpenAlexAccess | None = None
    locations: list[OpenAlexLocation] = []


class OpenAlexPage(BaseModel):
    results: list[OpenAlexWork]


class WikipediaSearch(Fetching):
    """English Wikipedia's API: free, no key; every article, as plain text. For topics papers don't cover (a
    city, its history and art; the user, 2026-10-19: a guide to Venice). A Wikipedia article is a secondary
    source: good for history and background, and cited by its title and a link."""

    API = "https://en.wikipedia.org/w/api.php"
    ARTICLE = "https://en.wikipedia.org/wiki/{title}"
    PAUSE_S = 0.5
    AGENT = "agentswarm-learn/0.1 (https://github.com/andreasatle/agentswarm; a tutorial from sources)"

    def search(self, query: str, limit: int) -> list[Candidate]:
        return self.pages({"generator": "search", "gsrsearch": query, "gsrlimit": limit, "gsrnamespace": 0})

    def titled(self, title: str) -> Candidate | None:
        found = self.pages({"titles": title, "redirects": 1})
        return found[0] if found else None

    def pages(self, chosen: dict[str, str | int]) -> list[Candidate]:
        query = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "prop": "extracts|info",
            "exintro": 1,
            "explaintext": 1,
            "exlimit": "max",
            **chosen,
        }
        answer = WikipediaAnswer.model_validate_json(
            self.fetch(self.API + "?" + urllib.parse.urlencode(query))
        )
        pages = sorted(answer.query.pages if answer.query is not None else [], key=lambda p: p.index or 0)
        return [self.candidate(p) for p in pages if not p.missing]

    @classmethod
    def candidate(cls, page: "WikipediaPage") -> Candidate:
        name = page.title.replace(" ", "_")
        return Candidate(
            id=f"wikipedia:{name}",
            title=page.title,
            authors=("Wikipedia",),
            year=int(page.touched[:4]) if page.touched else 0,
            abstract=" ".join((page.extract or "").split()),
            site="Wikipedia",
            kind="txt",
            page=cls.ARTICLE.format(title=urllib.parse.quote(name)),
        )

    def download(self, paper: Candidate, path: Path) -> None:
        title = paper.title
        query = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "prop": "extracts",
            "explaintext": 1,
            "titles": title,
            "redirects": 1,
        }
        answer = WikipediaAnswer.model_validate_json(
            self.fetch(self.API + "?" + urllib.parse.urlencode(query))
        )
        pages = answer.query.pages if answer.query is not None else []
        text = pages[0].extract if pages and not pages[0].missing else None
        if not text:
            raise OSError(f"Wikipedia has no text for {title}")
        path.write_text(f"{title}\n\n{text}\n")


class WikipediaPage(BaseModel):
    title: str
    missing: bool = False
    extract: str | None = None
    touched: str | None = None
    index: int | None = None


class WikipediaPages(BaseModel):
    pages: list[WikipediaPage] = []


class WikipediaAnswer(BaseModel):
    query: WikipediaPages | None = None


class TavilyQuery(Frozen):
    query: str
    max_results: int
    search_depth: str = "basic"  # 1 credit; "advanced" is 2


class TavilyResult(BaseModel):
    model_config = ConfigDict(frozen=True)  # the service adds fields; only these are read

    url: str
    title: str
    content: str = ""  # the passage of the page that matched
    published_date: str | None = None  # given for news results


class TavilyResults(BaseModel):
    results: list[TavilyResult] = []


class TavilyExtract(Frozen):
    urls: list[str]
    extract_depth: str = "basic"  # 1 credit per 5 pages; never charged for a page that fails


class TavilyPage(BaseModel):
    url: str
    raw_content: str | None = None


class TavilyExtracted(BaseModel):
    results: list[TavilyPage] = []


class Holes:
    """Words a page's extract lost, which leave a preposition before a stop: "transposed into national law
    by . It applies ... as of ." (EUR-Lex's summary of the product liability directive, ai-regulation,
    2026-12-22: the writer took the lost dates for ones not yet set, and called the directive not yet
    applicable, 13 days after it applied; the same page extracted again had them)."""

    PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        r"\b(by|of|on|from|until|before|after|since)[ ]+(?=[.,;)](?!\d|[ ]?\.))"
    )
    MARK: ClassVar[str] = "[missing from this copy of the page]"

    @classmethod
    def count(cls, text: str) -> int:
        return len(cls.PATTERN.findall(text))

    @classmethod
    def marked(cls, text: str) -> str:
        return cls.PATTERN.sub(rf"\1 {cls.MARK}", text)


class TavilySearch(Fetching):
    """The open web through Tavily's search API (goal 14; docs/design/web-research.md): ranked pages for a
    query, and a page's text cleaned of its navigation, so no scraping code of ours meets a site. A key in the
    environment (TAVILY_API_KEY); 1,000 free credits a month, a search 1 credit, 5 pages' text 1 credit. A web
    page is cited by its site, its title and its link."""

    API = "https://api.tavily.com"
    KEY = "TAVILY_API_KEY"
    PAUSE_S = 0.2

    def __init__(
        self,
        catalogue: Catalogue | None = None,
        key: str | None = None,
        papers: Sequence[PaperSearch] = (),
    ) -> None:
        self._catalogue = catalogue  # where a found paper's authors are looked up by its title
        self._key = key
        # where a known title is looked up, in order: the web has no catalogue of titles, and its keyword
        # searches find pages about a thread's words, not the canonical papers the planner names (2026-11-26:
        # 11 well-known arXiv papers added by hand in two runs; mathlib, AlphaEvolve, SWE-bench before)
        self._papers = tuple(papers)

    def post(self, path: str, body: BaseModel) -> bytes:
        key = self._key or os.environ.get(self.KEY)
        if not key:
            raise OSError(f"web search needs {self.KEY} in the environment (.env)")
        request = urllib.request.Request(
            self.API + path,
            data=body.model_dump_json().encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(request, timeout=self.TIMEOUT_S) as response:
            data: bytes = response.read()
        time.sleep(self.PAUSE_S)
        return data

    def search(self, query: str, limit: int) -> list[Candidate]:
        found = TavilyResults.model_validate_json(
            self.post("/search", TavilyQuery(query=query, max_results=min(limit, 20)))
        )
        return [self.candidate(r) for r in found.results]

    def titled(self, title: str) -> Candidate | None:
        """The paper with this title in the first scholarly index that has it (arXiv before OpenAlex: its
        PDFs always let a program download them)."""
        for index in self._papers:
            try:
                found = index.titled(title)
            except OSError:  # an index that is down: the next may have it
                continue
            if found is not None:
                return found
        return None

    @staticmethod
    def web(paper: Candidate) -> bool:
        return paper.id.startswith("web:")

    # a page's language and tracking parameters: Google's canonical-URL guide came in Chinese ("?hl=zh-TW",
    # seo-small-sites, 2026-12-16) and Anthropic's study with "?source=post_page-..." (agentic-misalignment)
    DROPPED: ClassVar[re.Pattern[str]] = re.compile(r"^(?:hl|lang|source|ref|fbclid|gclid|utm_\w+)$", re.I)

    @classmethod
    def cleaned(cls, url: str) -> str:
        """The address without its language and tracking parameters, so the page comes in its own language."""
        parts = urllib.parse.urlsplit(url)
        kept = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not cls.DROPPED.match(k)
        ]
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(kept)))

    def candidate(self, result: TavilyResult) -> Candidate:
        result = result.model_copy(update={"url": self.cleaned(result.url)})
        site = (urllib.parse.urlparse(result.url).hostname or result.url).removeprefix("www.")
        dated = re.match(r"\d{4}", result.published_date or "")
        arxiv = re.search(r"arxiv\.org/(?:abs|pdf|html)/((\d{2})\d{2}\.\d{4,5})", result.url)
        if arxiv and dated is None:  # an arXiv id starts with its year and month: 2001.08361 is 2020
            dated = re.match(r"\d{4}", f"20{arxiv.group(2)}")
        return Candidate(
            id=f"web:{result.url}",
            title=Candidate.web_title(result.title) if result.title.strip() else result.url,
            authors=(site,),
            year=int(dated.group(0)) if dated else 0,  # no date: not the year it was read (2026-11-13)
            abstract=" ".join(result.content.split()),
            site=site,
            # An arXiv page is the paper's abstract: the paper itself is its PDF, which arXiv lets programs
            # download (2026-11-10: Kaplan et al. came as 7 KB of abstract page)
            kind="pdf" if arxiv else "txt",
            pdfs=(ArxivSearch.PDF.format(id=arxiv.group(1)),) if arxiv else (),
            page=result.url,
        )

    def download(self, paper: Candidate, path: Path) -> None:
        if paper.pdfs or not self.web(paper):  # an index's paper: its PDF, or the user fetches it
            Fetching.download(self, paper, path)
            return
        text = self.extract(paper.page)
        if not text:
            raise OSError(f"no text could be taken from {paper.page}")
        if Holes.count(text):  # extracted again, it may be whole; what is still missing is marked as missing
            text = Holes.marked(min((text, *self.again(paper.page, len(text))), key=Holes.count))
        path.write_text(f"{paper.title}\n{paper.page}\n\n{text.strip()}\n")

    SAME: ClassVar[float] = (
        0.5  # of the first copy's length: a much shorter text is another page, or an error
    )

    def again(self, page: str, length: int) -> list[str]:
        """The page's text once more, and from its address without the query, which can be what loses words:
        EUR-Lex gave the directive's dates without "?fromSummary=09" and never with it (2026-12-22)."""
        plain = urllib.parse.urlunsplit(urllib.parse.urlsplit(page)._replace(query=""))
        texts = [self.extract(address) or "" for address in dict.fromkeys((page, plain))]
        return [t for t in texts if self.SAME * length <= len(t) <= length / self.SAME]

    def extract(self, page: str) -> str | None:
        extracted = TavilyExtracted.model_validate_json(self.post("/extract", TavilyExtract(urls=[page])))
        return next((r.raw_content for r in extracted.results if r.raw_content), None)

    def described(self, paper: Candidate) -> Candidate:
        """The page's own authors, year and title, from its citation metadata or its PDF; the search's
        record where the page says nothing or can't be fetched. Searched sources were cited by their site,
        undated, under the search's title (principia-to-lean, 2026-11-22: seven Stanford Encyclopedia
        entries, each naming its author and date)."""
        if not self.web(paper):  # an index's record is the paper's own
            return paper
        url = WebPage.landing(paper.page) or paper.page  # an arXiv PDF: its abstract page
        try:
            said = WebPage.metadata(url, self.fetch(url))
        except OSError:  # a site that refuses programs (dl.acm.org): the catalogue may still know the paper
            said = PageMetadata()
        said = said.over(PageMetadata(title=Candidate.web_title(paper.title)))
        return (
            WebPage(self._catalogue).catalogued(said, paper.page).onto(paper)
        )  # its title without "... - PyTorch" too

    def pdfs(self, title: str) -> tuple[str, ...]:
        """Open PDFs of the paper with this title, found on the web: an author's page or a university's
        repository often serves what the indexes don't (2026-12-08, rsi-requirements: Good 1965 and
        Schmidhuber's Goedel machine, added by hand). Only results that name the title and are PDFs."""
        found = TavilyResults.model_validate_json(
            self.post("/search", TavilyQuery(query=f'"{title}" pdf', max_results=self.PDF_RESULTS))
        )
        wanted = {w for w in self.words(title) if len(w) > 3}
        links: list[str] = []
        for result in found.results:
            named = set(self.words(f"{result.title} {result.content} {result.url}"))
            is_pdf = urllib.parse.urlparse(result.url).path.lower().endswith(".pdf")
            if is_pdf and wanted and len(wanted & named) >= self.NAMED * len(wanted):
                links.append(result.url)
        return tuple(links)

    PDF_RESULTS = 8
    NAMED = 0.8  # share of the title's longer words a result must name: not a paper that only cites it


class WideSearch(TavilySearch):
    """The open web and the paper indexes together, the studio's default (the user, 2026-12-25: one source
    for a run is "very limited"). Searched on the web alone, a study the planner didn't name was found only if
    some page about it ranked. Every query also goes to the first index that answers, a few papers to each
    page of results; titles, downloads and records are the web search's, which knows both kinds."""

    PAPERS: ClassVar[int] = 4  # papers for each query, beside the web's results

    def __init__(
        self, catalogue: Catalogue, papers: Sequence[PaperSearch], indexes: Sequence[PaperSearch]
    ) -> None:
        super().__init__(catalogue, papers=papers)
        self._indexes = tuple(indexes)  # for keywords: the next is asked when one is down or refuses

    def search(self, query: str, limit: int) -> list[Candidate]:
        """A paper, then a page, and so on: of a paper found both ways the index's record is kept."""
        pages = super().search(query, limit)
        papers = self.indexed(query, min(limit, self.PAPERS))
        pairs = itertools.zip_longest(papers, pages)
        return [found for pair in pairs for found in pair if found is not None]

    def indexed(self, query: str, limit: int) -> list[Candidate]:
        for index in self._indexes:
            with contextlib.suppress(OSError, ValueError):
                return index.search(query, limit)
        return []


class PageMetadata(Frozen):
    """What a page or PDF says about itself; each field empty where it says nothing."""

    title: str = ""
    authors: tuple[str, ...] = ()  # people, forename first, as the catalogues give them
    year: int = 0
    organisation: str = ""  # the author when it is a body: a team, a company's blog, a repository's owner
    venue: str = ""  # a catalogued paper's journal or proceedings

    def over(self, other: "PageMetadata") -> "PageMetadata":
        """These fields, and the other's where these are empty."""
        return PageMetadata(
            title=self.title or other.title,
            authors=self.authors or other.authors,
            year=self.year or other.year,
            organisation=self.organisation or other.organisation,
            venue=self.venue or other.venue,
        )

    def onto(self, paper: Candidate) -> Candidate:
        """The paper with what this says about it: its own title, people, body and venue; a year only where
        the paper has none (a search's date is the page's own)."""
        return paper.model_copy(
            update={
                "title": Candidate.web_title(self.title) if self.title else paper.title,
                "authors": self.authors or paper.authors,
                "year": paper.year or self.year,
                "organisation": self.organisation or paper.organisation,
                "venue": self.venue or paper.venue,
            }
        )


class WebPage(Fetching):
    """A page the user names (an official site: UNESCO, a city's tourism office), kept as HTML and cited by
    its title, its site and a link; and what any page or PDF says about itself (its citation metadata)."""

    TITLE: ClassVar[re.Pattern[str]] = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
    META: ClassVar[re.Pattern[str]] = re.compile(r"<meta\s[^>]*>", re.I)
    ATTRIBUTE: ClassVar[re.Pattern[str]] = re.compile(r"""([\w:.-]+)\s*=\s*(["'])(.*?)\2""", re.S)
    TITLES: ClassVar[tuple[str, ...]] = ("citation_title", "dc.title", "og:title")
    AUTHORS: ClassVar[tuple[str, ...]] = (
        "citation_author",
        "dc.creator",
        "author",
        "article:author",  # Open Graph: a name, or a profile's address (skipped)
    )  # the first that names any
    LINKED: ClassVar[re.Pattern[str]] = re.compile(
        r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.I | re.S
    )
    # schema.org types whose author and date are the page's (a site's own Organization node is not)
    ARTICLES: ClassVar[frozenset[str]] = frozenset(
        {"Article", "BlogPosting", "NewsArticle", "TechArticle", "ScholarlyArticle", "Report", "WebPage"}
    )
    REPOSITORY: ClassVar[re.Pattern[str]] = re.compile(r"^https?://(?:www\.)?github\.com/([\w.-]+)/[\w.-]+")

    def __init__(self, catalogue: Catalogue | None = None) -> None:
        self._catalogue = catalogue  # where a paper's authors are looked up by its title; None: not looked up

    JOINING: ClassVar[frozenset[str]] = frozenset(
        {"and", "of", "for", "the", "in", "on", "with", "to", "a", "an"}
    )
    # a PDF's Title that is its file's name, not its title ("Microsoft Word - A computer-checked proof...doc")
    FILE_TITLE: ClassVar[re.Pattern[str]] = re.compile(r"^Microsoft \w+ - |\.(?:docx?|tex|dvi|pdf)$", re.I)
    # nor is an address, or a journal's copyright line ("() 1993 Society for Industrial and Applied
    # Mathematics", its sign lost in the scan: Higham's paper in numerical-computing, 2026-12-25)
    NO_TITLE: ClassVar[re.Pattern[str]] = re.compile(
        r"^https?://|^(?:\(c?\)|\u00a9|copyright\b(?: \u00a9| \(c\))?)\s*(?:19|20)\d{2}\b"
        # nor the line that says who took part: a report by the World Economic Forum was listed as "In
        # collaboration with Boston Consulting Group" (self-driving-future, 2026-12-26)
        r"|^(?:in (?:collaboration|partnership|cooperation) with|prepared (?:by|for)) ",
        re.I,
    )
    MARKS: ClassVar[str] = (
        " *\u2217\u2020\u2021"  # footnote marks after a title (Wadler: an asterisk operator)
    )

    @classmethod
    def proper(cls, title: str) -> bool:
        """Whether a title is one, and not a file's name, an address, a copyright line, a byline or a number:
        a paper that opens with its page number was listed as "389" (checkpointing, 2026-12-28)."""
        return (
            cls.WORD.search(title) is not None
            and not cls.FILE_TITLE.search(title)
            and not cls.NO_TITLE.search(title)
        )

    WORD: ClassVar[re.Pattern[str]] = re.compile(r"[^\W\d_]{2}|[\u3040-\u9fff]")  # letters of any script

    def record(self, url: str) -> tuple[Candidate, bytes]:
        data = self.fetch(url)
        pdf = data.startswith(
            b"%PDF"
        )  # a named paper, not a page (lean-lang.org/papers/lean4.pdf, 2026-11-21)
        said = self.metadata(url, data)
        landing = self.landing(url)
        if pdf and landing:  # an arXiv PDF names no authors; its abstract page does
            with contextlib.suppress(OSError):
                said = self.metadata(landing, self.fetch(landing)).over(said)
        said = self.catalogued(said, url)
        found = None if pdf else self.TITLE.search(data.decode("utf-8", "replace"))
        title = said.title or (html.unescape(" ".join(found.group(1).split())) if found else "")
        site = (urllib.parse.urlparse(url).hostname or url).removeprefix("www.")
        candidate = Candidate(
            id=f"web:{url}",
            title=Candidate.web_title(title) if title else url,
            authors=said.authors or (site,),
            year=said.year,
            abstract="",
            site=site,
            kind="pdf" if pdf else "html",
            page=url,
            organisation=said.organisation,
            venue=said.venue,
        )
        return candidate, data

    # a publisher's page has the paper's DOI in its address (onlinelibrary.wiley.com/doi/10.1002/aaai.70096)
    DOI: ClassVar[re.Pattern[str]] = re.compile(
        r"/(10\.\d{4,9}/[^?#]+?)(?:/(?:full|pdf|epdf|abstract|html))?/?(?:[?#]|$)"
    )

    def catalogued(self, said: PageMetadata, url: str = "") -> PageMetadata:
        """What a page or PDF says, with a paper's people, year and venue from the catalogue when it names no
        people; as it is when the catalogue doesn't have it, or can't be reached. Looked up by the DOI in its
        address first, its title then the catalogue's too: a page that refuses programs is known only by the
        search's title, which carried the author's name and matched no work (ai-products, 2026-12-24)."""
        if said.authors or self._catalogue is None:
            return said
        doi = self.DOI.search(url)
        try:
            work = self._catalogue.identified(doi.group(1)) if doi else None
            if work is not None and work.authors:
                return PageMetadata(
                    title=work.title, authors=work.authors, year=work.year, venue=work.venue
                ).over(said)
            work = self._catalogue.catalogued(said.title) if said.title else None
        except (OSError, ValueError):
            return said
        if work is None or not work.authors:
            return said
        whole = work.title if Candidate.CUT.search(said.title) else ""
        return PageMetadata(title=whole, authors=work.authors, year=work.year, venue=work.venue).over(said)

    @classmethod
    def metadata(cls, url: str, data: bytes) -> PageMetadata:
        """A page's title and authors from its citation metadata (citation_*, Dublin Core, Open Graph), its
        year from that or its address; a PDF's from its own properties and first lines."""
        if data.startswith(b"%PDF"):
            return cls.pdf_described(url, data)
        page = data.decode("utf-8", "replace")
        metas = cls.metas(page)
        linked = cls.linked(page)
        titles = [v for key in cls.TITLES for k, v in metas if k == key and v]
        label = cls.label(url, page)
        title = next((t for t in titles if cls.own(t, page, label)), "") or linked.title
        authors: tuple[str, ...] = ()
        for key in cls.AUTHORS:
            authors = tuple(
                cls.forename_first(v)
                for k, v in metas
                if k == key and v and not v.startswith("http") and not cls.login(v)
            )
            if authors:
                break
        owner = cls.REPOSITORY.match(url)
        named = next((v for k, v in metas if k == "og:site_name" and v), "")
        # a site's name that is a folder of its address is a generator's default, not a publisher: Jekyll
        # named a Portland State course page "courses" (ai-security, 2026-12-11: cited as by "courses")
        if named.lower() in urllib.parse.urlparse(url).path.lower().split("/"):
            named = ""
        return PageMetadata(
            title=title,
            authors=authors or linked.authors,
            year=cls.published(url, data) or linked.year,
            # a repository's owner before the site's name: "deepseek-ai", not "GitHub"
            organisation=owner.group(1) if owner else linked.organisation or named or label,
        )

    @classmethod
    def own(cls, title: str, page: str, label: str) -> bool:
        """Whether a title in the metadata is the page's and not the site's banner: it shares a word with
        what the browser shows. A blog gave "Michael Brenndoerfer | Data & AI, Private Equity, Technology" as
        every article's citation_title, and another its owner's name (`label`) as every page's og:title
        (numerical-computing, 2026-12-25)."""
        shown = cls.shown(page)
        words = set(Fetching.words(shown))
        shares = not words or bool(words & {w for w in Fetching.words(title) if len(w) > 2})
        return shares and (not label or Fetching.words(title) != Fetching.words(label))

    @classmethod
    def shown(cls, page: str) -> str:
        """The title the browser shows."""
        found = cls.TITLE.search(page)
        return " ".join(html.unescape(found.group(1)).split()) if found else ""

    @classmethod
    def label(cls, url: str, page: str) -> str:
        """The name a site gives itself after its pages' titles (" | OECD", " - Marvin van Aalst"), known
        as its own by its address; empty when the title ends in anything else."""
        separators = list(Candidate.SEPARATOR.finditer(shown := cls.shown(page)))
        if not separators:
            return ""
        label = shown[separators[-1].end() :]
        name = ReadingFolder.letters(label)
        host = (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")
        domain = max(host.split(".")[:-1], key=len, default="")
        known = len(name) >= 3 and (
            name in ReadingFolder.letters(host) or ReadingFolder.letters(domain) in name
        )
        return label if known else ""

    @classmethod
    def linked(cls, page: str) -> PageMetadata:
        """The article's title, people (or body) and year from the page's schema.org data (JSON-LD), which
        many blogs carry instead of citation tags (NVIDIA's, Hugging Face's, HoneyHive's: moe-serving)."""
        for block in cls.LINKED.findall(page):
            try:
                data: object = json.loads(block.strip())
            except ValueError:
                continue
            for node in cls.nodes(data):
                if not set(cls.texts(node.get("@type"))) & cls.ARTICLES or "author" not in node:
                    continue
                people, bodies = cls.people(node.get("author"))
                headline = node.get("headline")
                dated = re.match(r"\d{4}", str(node.get("datePublished") or ""))
                return PageMetadata(
                    title=" ".join(headline.split()) if isinstance(headline, str) else "",
                    authors=people,
                    year=int(dated.group(0)) if dated else 0,
                    organisation=bodies[0] if bodies and not people else "",
                )
        return PageMetadata()

    @staticmethod
    def items(data: object) -> list[object]:
        """A JSON value as a list: a list's items, or the value alone."""
        return list(cast(list[object], data)) if isinstance(data, list) else [data]

    @classmethod
    def texts(cls, data: object) -> list[str]:
        return [t for t in cls.items(data) if isinstance(t, str)]

    @classmethod
    def nodes(cls, data: object) -> list[dict[str, object]]:
        """Every object in a JSON-LD block, those in a list or an @graph included, in order."""
        if isinstance(data, dict):
            node = cast(dict[str, object], data)
            return [node, *cls.nodes(node.get("@graph", []))]
        items = cls.items(data)
        return [] if items == [data] else [n for item in items for n in cls.nodes(item)]

    @classmethod
    def people(cls, author: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """A schema.org author field's people and bodies (Organization), by name."""
        people: list[str] = []
        bodies: list[str] = []
        for item in cls.items(author):
            if isinstance(item, str) and item.strip() and not cls.login(item):
                people.append(" ".join(item.split()))
            elif isinstance(item, dict):
                node = cast(dict[str, object], item)
                name = node.get("name")
                if isinstance(name, str) and name.strip():
                    body = "Organization" in cls.texts(node.get("@type"))
                    if body or not cls.login(name):
                        (bodies if body else people).append(" ".join(name.split()))
        return tuple(people), tuple(bodies)

    ACCOUNTS: ClassVar[frozenset[str]] = frozenset({"admin", "administrator", "webmaster"})

    @classmethod
    def login(cls, author: str) -> bool:
        """Whether a page's author is the account it was posted from, not a name: one word without a capital,
        or an administrator's. Two pages were cited as by "admin" and "schenkadmin" (ai-regulation-2,
        2026-12-24); without it, the page's next author, its body or its site is cited."""
        words = author.split()
        return (len(words) == 1 and author.strip().islower()) or (
            bool(words) and words[-1].lower() in cls.ACCOUNTS
        )

    @classmethod
    def metas(cls, page: str) -> list[tuple[str, str]]:
        """Each <meta> tag's name (or property, or itemprop), lower case, and its content, in order."""
        found: list[tuple[str, str]] = []
        for tag in cls.META.findall(page):
            attributes = {k.lower(): html.unescape(v) for k, _, v in cls.ATTRIBUTE.findall(tag)}
            name = attributes.get("name") or attributes.get("property") or attributes.get("itemprop")
            if name and "content" in attributes:
                found.append((name.lower(), " ".join(attributes["content"].split())))
        return found

    @staticmethod
    def forename_first(author: str) -> str:
        """ "Irvine, Andrew David" as "Andrew David Irvine"; a name without one comma as it is."""
        parts = [p.strip() for p in author.split(",")]
        return f"{parts[1]} {parts[0]}" if len(parts) == 2 and all(parts) else author

    # a journal's own citation year first; then Dublin Core, Open Graph, schema.org
    DATED: ClassVar[tuple[str, ...]] = (
        "citation_publication_date",
        "dc.date",
        "article:published_time",
        "datepublished",
    )
    JSON_DATE: ClassVar[re.Pattern[str]] = re.compile(r'"datePublished"\s*:\s*"(\d{4})')
    ARXIV: ClassVar[re.Pattern[str]] = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{2})(\d{2})\.\d{4,5}")
    ARXIV_ID: ClassVar[re.Pattern[str]] = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})")
    YEAR: ClassVar[re.Pattern[str]] = re.compile(r"\b(?:19|20)\d{2}\b")
    URL_DATE: ClassVar[re.Pattern[str]] = re.compile(r"/((?:19|20)\d{2})[/-](?:0[1-9]|1[0-2])(?:[/-]|$)")

    @classmethod
    def landing(cls, url: str) -> str | None:
        """An arXiv paper's abstract page, whose citation tags name its title, authors and date: its PDF
        names none, so Branch-Train-MiX was cited as "arxiv.org" (moe-systems-2, 2026-11-22). None for other
        addresses."""
        found = cls.ARXIV_ID.search(url)
        return f"https://arxiv.org/abs/{found.group(1)}" if found else None

    @classmethod
    def published(cls, url: str, page: bytes) -> int:
        """The year a named page or paper came out, from its address (arXiv's yymm number) or its metadata; 0
        when neither says, shown as "n.d." (the fetch year was used before, so FunSearch, 2023, was cited as
        2026; lean-agents-why, 2026-11-21)."""
        arxiv = cls.ARXIV.search(url)
        if arxiv:
            return 2000 + int(arxiv.group(1))
        text = page.decode("utf-8", "replace")
        metas = cls.metas(text)
        for key in cls.DATED:  # "2026-09-15T17:00", or "May 5, 2025" (lmsys.org)
            year = next((cls.YEAR.search(v) for k, v in metas if k == key and cls.YEAR.search(v)), None)
            if year:
                return int(year.group(0))
        found = cls.JSON_DATE.search(text)
        if found:
            return int(found.group(1))
        dated = cls.URL_DATE.search(url)  # a blog's address: /blog/2025-05-05-large-scale-ep, /2024/03/
        return int(dated.group(1)) if dated else 0

    @classmethod
    def pdf_described(cls, url: str, data: bytes) -> PageMetadata:
        """A PDF's title (its Title property unless that is a file name, else its first lines) and year (an
        arXiv number, else the file's creation date: Wadler 2015, Gonthier 2005, Lean 4 2021 in
        principia-to-lean). Its authors only from a byline on the first page ("By Will Rinehart"): the Author
        property is often a login ("gonthier"), and without a byline a think tank's testimony was cited as
        "aei.org" (ai-roi, 2026-12-13)."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "named.pdf"
            path.write_bytes(data)
            info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, check=False).stdout
            first = subprocess.run(
                ["pdftotext", "-l", "1", "-enc", "UTF-8", str(path), "-"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
        fields = {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in info.splitlines())}
        meta = fields.get("Title", "")
        title = next(filter(cls.proper, (meta, cls.first_title(first))), "") or cls.in_capitals(first)
        arxiv = cls.ARXIV.search(url)
        created = cls.YEAR.search(fields.get("CreationDate", ""))
        year = 2000 + int(arxiv.group(1)) if arxiv else int(created.group(0)) if created else 0
        return PageMetadata(title=title, authors=cls.bylined(first), year=year)

    @classmethod
    def bylined(cls, text: str) -> tuple[str, ...]:
        """The author a line "By Will Rinehart" names, footnote marks dropped; none without such a line."""
        byline = cls.BYLINE.search(text)
        return (byline.group(1),) if byline else ()

    NAME: ClassVar[str] = r"[A-Z][a-zA-Z\u00c0-\u024f'.-]+"  # one word of a name, no footnote marks
    BYLINE: ClassVar[re.Pattern[str]] = re.compile(
        rf"^[ \t]*By ({NAME}(?: {NAME}){{1,3}})[ \t\d*\u00b9\u00b2\u00b3\u2020\u2021]*$", re.M
    )

    HEADING: ClassVar[re.Pattern[str]] = re.compile(r"^#\s+(\S.*)$", re.M)
    OPENING: ClassVar[int] = 3000  # characters of a text searched for its heading

    @classmethod
    def quoted(cls, paper: Candidate, text: str) -> Candidate:
        """A paper cited as its site, under the people, year and title its own "Please quote as:" line gives
        (ai-products, 2026-12-24)."""
        quoted = cls.QUOTED.search(text[: cls.OPENING])
        if quoted is None or paper.authors != (paper.site,):
            return paper
        people = tuple(f"{given.strip()} {name.strip()}" for name, given in cls.LISTED.findall(quoted[1]))
        if not people:
            return paper
        title = re.split(r"(?<=\w)\.(?:\s|$)", quoted[3])[0].strip()
        return paper.model_copy(update={"title": title, "authors": people, "year": int(quoted[2])})

    @classmethod
    def retitled(cls, paper: Candidate, text: str) -> Candidate:
        """A paper the search gave no title, or a cut one, under its text's own: the search named two PDFs
        "ai-policy-statement_0.pdf" and "6337_The_Landscape_of_Agentic_.pdf", and their sites refused the
        PDF itself (ai-regulation-2, rl-agentic); a third by its address (numerical-computing). The first
        heading; else the first words in capitals; else a file's name without its extension and joining
        marks. A cut title only under the heading it is the start of, also one its site cut inside a word and
        left unmarked ("... An implementation of checkpointing f", checkpointing, 2026-12-28)."""
        headings = [" ".join(h.split()) for h in cls.HEADING.findall(text[: cls.OPENING])]
        if Candidate.CUT.search(paper.title):
            start = ReadingFolder.letters(Candidate.CUT.sub("", paper.title))
            whole = next((h for h in headings if ReadingFolder.letters(h).startswith(start)), paper.title)
            return paper.model_copy(update={"title": whole})
        if cls.proper(paper.title):
            whole = next((h for h in headings if cls.cut_in_word(paper.title, h)), paper.title)
            return paper.model_copy(update={"title": whole})
        title = cls.first_title("\n".join(headings)) if headings else cls.in_capitals(text)
        if not title and cls.FILE_TITLE.search(paper.title) and not cls.NO_TITLE.search(paper.title):
            title = " ".join(re.split(r"[\W_]+", cls.FILE_TITLE.sub("", paper.title))).strip()
        return paper.model_copy(update={"title": title or paper.title})

    @staticmethod
    def cut_in_word(title: str, heading: str) -> bool:
        """Whether the title is the heading's start and ends inside one of its words."""
        start, rest = heading[: len(title)], heading[len(title) :]
        return (
            len(title.split()) >= OpenAlexSearch.CUT_WORDS
            and start.lower() == title.lower()
            and rest[:1].isalnum()
        )

    def credited(self, paper: Candidate, text: str) -> Candidate:
        """A page cited as its site, with the people, year and venue of the work it holds: the catalogue's
        work of its title, or of its title without the subtitle, when the page's opening names every one of
        that work's authors. Two of Griewank's papers were cited as by "ems.press" and "REDI"
        (checkpointing, 2026-12-28)."""
        if self._catalogue is None or not paper.site or paper.authors != (paper.site,):
            return paper
        opening = ReadingFolder.letters(text[: self.OPENING])
        for title in dict.fromkeys((paper.title, paper.title.rsplit(": ", 1)[0])):
            try:
                work = self._catalogue.catalogued(title)
            except (OSError, ValueError):
                return paper
            if (
                work is not None
                and work.authors
                and all(ReadingFolder.letters(Candidate.surname(a)) in opening for a in work.authors)
            ):
                return paper.model_copy(
                    update={"authors": work.authors, "year": work.year, "venue": work.venue}
                )
        return paper

    @classmethod
    def in_capitals(cls, text: str) -> str:
        """The first words in capitals of a text's opening, as a title; empty when it has too few together. A
        footnote mark ends them ("... SUMMATION* NICHOLAS J. HIGHAM"), and a journal's abbreviated name
        ("SIAM J. SCI. COMPUT.") is none."""
        run: list[str] = []
        for word in (*text[: cls.OPENING].split(), ""):
            if not run and cls.PAGE_CODE.match(word):
                continue
            if word.isupper():
                run.append(word)
                if word[-1] not in cls.MARKS:
                    continue
            if len(run) >= cls.CAPITALS and sum(w.endswith(".") for w in run) < 2:
                return cls.first_title(" ".join(run))
            run = []
        return ""

    # "Please quote as: Benner, D., Janson, A. & Tan, C.-W. (2025). Less is More or More is Better?"
    QUOTED: ClassVar[re.Pattern[str]] = re.compile(
        r"^(?:Please )?(?:quote|cite)(?: this \w+)? as:?\s+(.+?)\s+\(((?:19|20)\d{2})\)\.?\s+(\S.*)$",
        re.M | re.I,
    )
    LISTED: ClassVar[re.Pattern[str]] = re.compile(r"([^,&]+),\s*((?:[A-Z]\.[- ]?)+)")
    PAGE_CODE: ClassVar[re.Pattern[str]] = re.compile(r"[A-Z]{0,2}\d+$")  # "1", "OO3" before a title
    CAPITALS: ClassVar[int] = 4  # words in capitals together that make a title

    @classmethod
    def first_title(cls, text: str) -> str:
        """A title from a PDF's first lines, joined where it breaks: after "and", "of"... ("The Lean 4 Theorem
        Prover and / Programming Language") or before one in lower case ("... Solving / with Large Language
        Models"), after a colon, or between capitals ("HISTORY OF INTERACTIVE THEOREM / PROVING"), and an
        all-capitals title in title case."""
        lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()][:3]
        title = lines[0].rstrip(cls.MARKS) if lines else ""
        for line in lines[1:]:
            joins = (
                title.rsplit(" ", 1)[-1].lower() in cls.JOINING
                or title.endswith(":")  # "Branch-Train-MiX: / Mixing Expert LLMs into ..." (moe-systems-2)
                # or the next line goes on with a small word: "Tree of Thoughts: Deliberate Problem Solving /
                # with Large Language Models", cut, missed by the catalogue, cited as its site (2026-12-12)
                or line.split(" ", 1)[0] in cls.JOINING
                or (title.isupper() and line.isupper())
            )
            if not joins:
                break
            title += " " + line.rstrip(cls.MARKS)
        if title.isupper():
            words = title.lower().split()
            title = " ".join(w if i and w in cls.JOINING else w.capitalize() for i, w in enumerate(words))
        return title


class WiderTitles:
    """A run's search, with the well-known papers its plan names looked up beyond it. The planner names the
    canonical papers of a topic, but a run searches one service, and a title it lacks was dropped: Good's 1965
    paper and Schmidhuber's Goedel machine aren't on arXiv, and the user added them by hand (rsi-requirements,
    2026-12-08; local-coding-models, 2026-11-27). So a title the run's service lacks is looked up in the other
    indexes, then in the catalogue (open or not) with an open PDF found on the web; a record with no PDF
    anywhere is still offered, for the user to fetch. Keyword searches stay the run's own."""

    def __init__(
        self,
        own: PaperSearch,
        indexes: Sequence[PaperSearch],
        catalogue: Catalogue | None = None,
        web: TavilySearch | None = None,
    ) -> None:
        self._own = own
        self._indexes = tuple(indexes)
        self._catalogue = catalogue
        self._web = web
        self._fetch = Fetching()  # a PDF found on the web, under a catalogue's record
        self._from: dict[str, PaperSearch | Fetching] = {}  # who found a paper the run's service didn't

    def search(self, query: str, limit: int) -> list[Candidate]:
        return self._own.search(query, limit)

    def titled(self, title: str) -> Candidate | None:
        for index in (self._own, *self._indexes):
            try:
                found = index.titled(title)
            except OSError:  # a service that is down: the next may have it
                continue
            if found is not None:
                if index is not self._own:
                    self._from[found.id] = index
                return found
        return self.elsewhere(title)

    def elsewhere(self, title: str) -> Candidate | None:
        """The catalogue's record of the title with the open PDFs the web has of it."""
        try:
            record = self._catalogue.catalogued(title) if self._catalogue is not None else None
            if record is None:
                return None
            pdfs = self._web.pdfs(record.title) if self._web is not None else ()
        except OSError:
            return None
        found = record.model_copy(update={"pdfs": (*pdfs, *record.pdfs)})
        self._from[found.id] = self._fetch
        return found

    def download(self, paper: Candidate, path: Path) -> None:
        self._from.get(paper.id, self._own).download(paper, path)

    def described(self, paper: Candidate) -> Candidate:
        return self._from.get(paper.id, self._own).described(paper)


class Originals:
    """The work itself where a search kept a stand-in for it, or nothing: a blog's summary of a paper, a
    catalogue's page with only the abstract, a poster under the paper's name, a publisher that refused the
    download. In ai-products (2026-12-24) all four came up, and Claude found the works by hand: the streaming
    study a blog linked to, the automation bias review on PubMed Central. Plain code: a text is taken for the
    work only when the work's title stands at its start, and in place of another only when it is longer."""

    THIN: ClassVar[int] = 600  # words: a shorter text is a summary, an abstract or a poster, not a work
    LONGER: ClassVar[int] = 2  # times the words of the text it takes the place of
    TRIED: ClassVar[int] = 5  # texts fetched for one work at most
    # another site's page of an arXiv paper, its abstract only (huggingface.co/papers/2010.06192, cited as
    # "Paper page" by numerical-computing, 2026-12-25)
    ARXIV_PAGE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:huggingface\.co/papers|alphaxiv\.org/\w+)/(\d{4}\.\d{4,5})"
    )
    ARXIV_LINK: ClassVar[re.Pattern[str]] = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})")

    def __init__(
        self,
        arxiv: Numbered,
        catalogue: Catalogue,
        web: TavilySearch | None,
        reader: "TextReader",
    ) -> None:
        self._arxiv = arxiv
        self._catalogue = catalogue
        self._web = web  # None: no web search's key is set
        self._reader = reader
        self._fetching = web or Fetching()

    def of(self, paper: Candidate, out: Path, file: str | None) -> tuple[Candidate, str] | None:
        """The work and its file in `out`; None when the paper's own text will do, or nothing better is
        found. `file`: the paper's file, None when it couldn't be downloaded."""
        text = self.text(out / file) if file is not None else ""
        words = len(text.split())
        if words >= self.THIN:
            return None
        for work in itertools.islice(self.candidates(paper, text, file is None), self.TRIED):
            path = out / work.download_name
            if path.exists():  # another source of this run, or the thin text itself
                path = path.with_stem(f"{path.stem}-whole")
            try:
                self._fetching.download(work, path)
            except (OSError, ValueError):
                continue
            found = self.text(path)
            named = work.kind == "txt" or self.opens(work.title, found)  # a page: known by its own title
            if named and len(found.split()) > max(words * self.LONGER, 1):
                return work, path.name
            path.unlink(missing_ok=True)
        return None

    def candidates(self, paper: Candidate, text: str, refused: bool) -> Iterator[Candidate]:
        """The works a thin text stands for, one link each: the arXiv papers it links to and names, then the
        paper itself wherever the catalogue or the web has it (`refused`: its own links were tried)."""
        for id in dict.fromkeys((*self.ARXIV_PAGE.findall(paper.page), *self.ARXIV_LINK.findall(text))):
            linked = self.quietly(lambda id=id: self._arxiv.numbered(id))
            if linked is not None and ReadingFolder.letters(linked.title) in ReadingFolder.letters(text):
                yield linked
        record = paper if not paper.site else self.quietly(lambda: self._catalogue.catalogued(paper.title))
        if record is None:  # a page of its own, short as it is
            return
        web = self._web
        found = self.quietly(lambda: web.pdfs(record.title)) if web is not None else None
        own = () if refused and record is paper else record.pdfs
        for link in dict.fromkeys((*own, *(found or ()))):
            yield record.model_copy(update={"pdfs": (link,), "kind": "pdf"})
        pages = self.quietly(lambda: web.search(record.title, self.TRIED)) if web is not None else None
        wanted = Fetching.words(record.title)
        for page in pages or ():
            if self.titled(page.title, wanted) and page.page != paper.page:
                # its text, under the record's names: the page is where it was read
                yield record.model_copy(update={"pdfs": (), "kind": "txt", "page": page.page, "id": page.id})

    @staticmethod
    def titled(title: str, wanted: list[str]) -> bool:
        """Whether a page's title is the work's, whole or before a site's label (" - PMC"). One that goes on
        is another text: a LinkedIn article, "Defeating Nondeterminism in LLM Inference: Same Prompt, Same
        Answer…", was kept as the lab's own under its authors (numerical-computing, 2026-12-25)."""
        ends = (len(title), *(label.start() for label in Candidate.SEPARATOR.finditer(title)))
        return any(Fetching.words(title[:end]) == wanted for end in ends)

    @staticmethod
    def quietly[T](lookup: Callable[[], T]) -> T | None:
        """What a service answers; None when it is down or refuses."""
        try:
            return lookup()
        except (OSError, ValueError):
            return None

    def text(self, path: Path) -> str:
        try:
            return self._reader.read(path)
        except (OSError, RuntimeError):
            return ""

    @staticmethod
    def opens(title: str, text: str) -> bool:
        """Whether the title stands at the text's start, whole or most of its words."""
        start = text[: ReadingFolder.OPENING]
        words = set(re.findall(r"[a-z0-9]+", start.lower()))
        return (
            ReadingFolder.letters(title) in ReadingFolder.letters(start)
            or ReadingFolder.covered(title, words) >= ReadingFolder.COVERED
        )


class PaperSource(StrEnum):
    OPENALEX = "openalex"  # every field
    ARXIV = "arxiv"  # machine learning, physics, maths: every paper open
    WIKIPEDIA = "wikipedia"  # background for topics papers don't cover: places, history, art
    WIDE = "web-and-papers"  # the web and the paper indexes together: a run's default
    WEB = "web"  # the open web through a search API: official sites, institutions, press, guides

    @property
    def queries(self) -> int:
        """Queries a search plan writes: the web needs one or two for every thread of a request (getting
        around, prices, what to see), a scholarly index fewer, each finding many papers."""
        return 8 if self in (PaperSource.WEB, PaperSource.WIDE) else PaperFinder.QUERIES

    @property
    def label(self) -> str:
        """The choice as the studio's form names it."""
        match self:
            case PaperSource.WIDE:
                return "the web and papers"
            case PaperSource.WEB:
                return "the web"
            case PaperSource.OPENALEX:
                return "papers from every field (OpenAlex)"
            case PaperSource.ARXIV:
                return "papers in computing, physics and maths (arXiv)"
            case PaperSource.WIKIPEDIA:
                return "Wikipedia"

    def search(self) -> PaperSearch:
        match self:
            case PaperSource.OPENALEX:
                return WiderTitles(OpenAlexSearch(), (ArxivSearch(),), OpenAlexSearch(), self.pdf_finder())
            case PaperSource.ARXIV:
                return WiderTitles(ArxivSearch(), (OpenAlexSearch(),), OpenAlexSearch(), self.pdf_finder())
            case PaperSource.WIKIPEDIA:
                return WikipediaSearch()
            case PaperSource.WIDE:
                openalex, arxiv = OpenAlexSearch(), ArxivSearch()
                wide = WideSearch(openalex, papers=(arxiv, openalex), indexes=(openalex, arxiv))
                return WiderTitles(wide, (), openalex, wide)
            case PaperSource.WEB:
                web = TavilySearch(OpenAlexSearch(), papers=(ArxivSearch(), OpenAlexSearch()))
                return WiderTitles(web, (), OpenAlexSearch(), web)

    def originals(self, reader: "TextReader") -> Originals | None:
        """What looks for a thin source's original; none for Wikipedia, whose articles are the source."""
        if self is PaperSource.WIKIPEDIA:
            return None
        return Originals(ArxivSearch(), OpenAlexSearch(), self.pdf_finder(), reader)

    @staticmethod
    def pdf_finder() -> TavilySearch | None:
        """The web search that finds a paper's open PDF, when its key is set: without one, a title no index
        has is still offered from the catalogue, for the user to fetch."""
        return TavilySearch() if os.environ.get(TavilySearch.KEY) else None


class QueryRequest(Frozen):
    """The payload a searcher receives: the topic, the reader, and the brief when the user wrote one."""

    topic: str
    reader_knows: str
    queries: int  # how many to write
    # The user's own brief: what the document must cover. 2026-11-10: planned from the topic line alone, a
    # search for an analysis of LLM scaling found nothing on costs, energy, new architectures or crash risk
    brief: str = ""
    # The questions the user approved (the run's scope): the threads, as they are. Empty: the plan lists them
    threads: tuple[str, ...] = ()


class SearchQueries(Frozen):
    """Your plan: the threads the document must cover, then short queries for the search service."""

    threads: list[str] = Field(
        default_factory=list,
        description="the questions the reader needs answered, one per thread of the topic (for a guide to a "
        "city: getting there, getting around, what to see, when to go, what it costs, its history)",
    )
    queries: list[str] = Field(description="short keyword queries, e.g. 'process reward model verification'")
    known: list[str] = Field(
        default_factory=list,
        description="exact titles of well-known papers on the topic you are sure exist (each is looked up)",
    )


class Thread(Frozen):
    """A question the document must answer, numbered so a pick can name it exactly."""

    number: int
    question: str


class PickRequest(Frozen):
    """The payload a picker receives: the topic, the reader and the candidates found."""

    topic: str
    reader_knows: str
    papers: int  # how many to pick
    brief: str = ""  # the user's own brief, when they wrote one
    threads: tuple[Thread, ...] = ()  # what the picks must cover between them, each at least once
    # what a person (or their stand-in) asked to search for at the sources pause: picks answer these first
    asked: tuple[str, ...] = ()
    candidates: tuple[Candidate, ...]


class PickedPaper(Frozen):
    id: str = Field(description="the candidate's id, exactly as given")
    why: str = Field(description="one sentence: what this source gives the document that the others don't")
    covers: int | None = Field(
        default=None, description="the number of the thread it answers (empty when none is listed)"
    )
    standing: Standing | None = Field(
        default=None, description="for a web page: what kind of publisher its site is; empty for a paper"
    )


class ReadingList(Frozen):
    """Your choice: the papers, in the order a reader should meet them."""

    papers: list[PickedPaper]


class Found(Frozen):
    paper: Candidate
    why: str
    covers: str = ""  # the thread of the request it was picked for
    file: str | None  # its file in the folder; None: not there yet (the download failed)
    words: int | None = None  # its text's length as downloaded; None: not known
    removed: str | None = None  # the file the user removed it as, at the sources pause (put back by name)


class SourceExcerpt(Frozen):
    """A downloaded source as the coverage check reads it: its start, then its passages on the open
    threads."""

    file: str
    title: str
    year: int | None  # None: no date
    words: int  # its whole length: a few hundred are an abstract or a summary, not the work
    text: str


class ThreadExcerpt:
    """What the coverage check reads of a source: its start, then the passages that best match each thread
    still open, taken in turn, within the same length. Until 2026-12-18 it read the first 12,000 characters
    only, and a long paper's answer further in was never seen: in the data run, Ouyang 2022's labeller
    agreement figures sit 27,000 characters in, and the annotation thread stayed open through two searches
    that had already found its sources (docs/design/web-research.md)."""

    HEAD = 4000  # characters of the start: the title, abstract and introduction say what a source is about
    PASSAGE = 800  # characters of a passage: a few sentences, so a 12,000 excerpt holds about ten
    GAP = " [...] "
    STOP: ClassVar[frozenset[str]] = frozenset(
        [
            "what",
            "which",
            "when",
            "where",
            "does",
            "with",
            "from",
            "that",
            "this",
            "they",
            "them",
            "their",
            "there",
            "these",
            "those",
            "into",
            "also",
            "have",
            "been",
            "more",
            "most",
            "much",
            "many",
            "some",
            "such",
            "than",
            "then",
            "each",
            "what",
            "how",
            "why",
            "used",
            "using",
            "uses",
            "kept",
            "high",
        ]
    )

    def __init__(self, size: int, chunker: Chunker | None = None) -> None:
        self._size = size
        self._chunker = chunker or Chunker(self.PASSAGE)

    @classmethod
    def terms(cls, text: str) -> set[str]:
        """A question's or passage's content words, plurals folded."""
        words = re.findall(r"[a-z][a-z0-9-]{3,}", text.lower())
        return {w[:-1] if w.endswith("s") and not w.endswith("ss") else w for w in words if w not in cls.STOP}

    def excerpt(self, text: str, threads: Sequence[str]) -> str:
        whole = PaperFinder.readable(text)
        if len(whole) <= self._size or not threads:
            return whole[: self._size]
        head = whole[: self.HEAD]
        passages = [PaperFinder.readable(p.text) for p in self._chunker.passages("", text)]
        later = [(n, p) for n, p in enumerate(passages) if p and p not in head]
        held = [self.terms(p) for _, p in later]
        documents = len(later) or 1
        weight = {term: math.log(1 + documents / sum(term in h for h in held)) for h in held for term in h}
        rankings: list[list[int]] = []
        for thread in threads:
            wanted = self.terms(thread)
            scored = [(sum(weight[t] for t in wanted & h), i) for i, h in enumerate(held)]
            rankings.append([i for score, i in sorted(scored, key=lambda x: (-x[0], x[1])) if score > 0])
        chosen: set[int] = set()
        room = self._size - len(head)
        while room > 0 and any(rankings):
            for ranking in rankings:
                while ranking and ranking[0] in chosen:
                    ranking.pop(0)
                if not ranking:
                    continue
                i = ranking.pop(0)
                cost = len(later[i][1]) + len(self.GAP)
                if cost <= room:
                    chosen.add(i)
                    room -= cost
        return head + "".join(self.GAP + later[i][1] for i in sorted(chosen))


class CoverageRequest(Frozen):
    """The payload of the coverage check: the threads the document must cover and the sources found."""

    topic: str
    reader_knows: str
    brief: str = ""
    threads: tuple[Thread, ...]
    sources: tuple[SourceExcerpt, ...]


class ThreadAnswer(Frozen):
    thread: int = Field(description="the thread's number, exactly as given")
    file: str | None = Field(default=None, description="the source that answers it; empty when none does")
    quote: str = Field(default="", description="the passage of that source that answers it, copied verbatim")
    weak: str = Field(
        default="",
        description="when a source answers it, but on weak evidence: why, in a few words ('only the "
        "abstract', 'one study from 1997', 'a vendor's blog'); empty when the evidence is strong",
    )
    queries: list[str] = Field(
        default_factory=list,
        description="when no source answers it, or only on weak evidence: one or two short, narrower queries "
        "that would find one that does",
    )
    known: list[str] = Field(
        default_factory=list,
        description="when no source answers it, or only on weak evidence: the exact titles of up to two "
        "well-known papers or articles that answer it, not among the sources, that you are sure exist (each "
        "is looked up)",
    )


class Coverage(Frozen):
    """For every thread: the source and passage that answer it, or the queries that might find one."""

    threads: list[ThreadAnswer]


class FollowUp(Frozen):
    """What a follow-up round searches for the threads no source answers yet."""

    queries: tuple[str, ...] = ()
    known: tuple[str, ...] = ()  # titles looked up before the queries are searched

    def also(self, other: "FollowUp") -> "FollowUp":
        return FollowUp(queries=(*self.queries, *other.queries), known=(*self.known, *other.known))


class CoveredThread(Frozen):
    """A thread a source answers, with the passage that shows it (checked to be in the source)."""

    thread: str
    file: str
    quote: str
    weak: str = ""  # why its evidence is weak, in the check's words; empty: strong


class SearchRound(Frozen):
    """One round of searching after the first: what was searched for, by whom, and the files it added; kept
    so a search that stalls can be read afterwards (ai-roi, 2026-12-13: the check's answers weren't kept)."""

    by: str  # FINDER for its own follow-ups, else who asked at the sources pause
    queries: tuple[str, ...] = ()
    titles: tuple[str, ...] = ()
    added: tuple[str, ...] = ()  # the files the round added

    FINDER: ClassVar[str] = "the finder"


class TextReader(Protocol):
    def read(self, path: Path) -> str: ...


class ReadingFolder(Frozen):
    """The papers picked for a topic, as kept beside their PDFs: papers.json for programs, papers.md for the
    user. Refreshed from the files actually there, whatever their names (the user, 2026-10-18: a PDF fetched
    by hand keeps the publisher's name, such as 9497.full.pdf)."""

    topic: str
    papers: tuple[Found, ...]
    threads: tuple[str, ...] = ()  # what the request needs covered, as the search plan listed it
    # threads answered by a quoted passage, at any check: a passage plain code found in its source stays
    # found, though a later check, a sampled model, may miss it (seo-small-sites 3, 7, 6 and
    # agentic-misalignment 6, 7, 6, 2026-12-16: the last check's count lost a covered thread)
    answered: tuple[CoveredThread, ...] = ()
    progress: tuple[
        int, ...
    ] = ()  # threads covered after each check: after the first search, after each round
    rounds: tuple[SearchRound, ...] = ()

    RECORDS: ClassVar[str] = "papers.json"
    LISTING: ClassVar[str] = "papers.md"
    OPENING: ClassVar[int] = 3000  # characters of a document searched for a paper's title

    @classmethod
    def load(cls, folder: Path) -> "ReadingFolder | None":
        path = folder / cls.RECORDS
        return cls.model_validate_json(path.read_text()) if path.is_file() else None

    def save(self, folder: Path) -> None:
        self.whole(folder / self.RECORDS, self.model_dump_json(indent=1) + "\n")
        self.whole(folder / self.LISTING, self.render())

    @staticmethod
    def whole(path: Path, text: str) -> None:
        """Written beside and swapped in, so a reader sees the old file or the new one, never an empty one:
        the studio refreshes the list on every page, and one request read it while another rewrote it
        (2026-11-25: "Invalid JSON: EOF while parsing")."""
        partial = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.partial")
        partial.write_text(text)
        os.replace(partial, path)

    def match(self, name: str, text: str) -> Found | None:
        """The paper a file holds: by its name; else by its DOI or its title on the first page; else by most
        of its title's words there (a two-column first page interleaves the title with the authors: Nishida et
        al. 2009, fetched by hand as bhn155.pdf, 2026-11-01)."""
        named = next((f for f in self.papers if f.file is not None and name == f.file), None)
        if named is not None:
            return named
        # A record kept for another file is that file's: a page that links to it near its top is not it (the
        # Lean community homepage, added by hand, took the record of the textbook it links to, 2026-11-21)
        free = [f for f in self.papers if f.file is None or f.file == name]
        start = text[: self.OPENING]
        opening = self.letters(start)
        for found in free:
            doi = self.doi(found.paper.page)
            if (doi and doi in start.lower()) or self.letters(found.paper.title) in opening:
                return found
        words = set(re.findall(r"[a-z0-9]+", start.lower()))
        scored = [(self.covered(f.paper.title, words), f) for f in free]
        best = max(scored, key=lambda pair: pair[0], default=(0.0, None))
        return best[1] if best[0] >= self.COVERED else None

    COVERED: ClassVar[float] = 0.9  # of a title's words found on the first page, for a match by words

    @staticmethod
    def doi(page: str) -> str:
        """The DOI in a landing page's address (https://doi.org/10.1093/cercor/bhn155), lower-cased."""
        found = re.search(r"10\.\d{4,9}/\S+", page)
        return found.group(0).lower() if found else ""

    @staticmethod
    def covered(title: str, words: set[str]) -> float:
        wanted = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2]
        return sum(w in words for w in wanted) / len(wanted) if len(wanted) >= 4 else 0.0

    OTHER: ClassVar[float] = 0.5  # of the title's words missing from a paper that isn't it
    LEGIBLE: ClassVar[int] = 50  # different words: fewer is a scan, which tells nothing

    @classmethod
    def another(cls, paper: Candidate, text: str) -> bool:
        """Whether a downloaded text is some other paper: it doesn't open with the title, nor with half its
        words. OpenAlex's link for Parasuraman and Riley (1997) served Alberdi et al.'s paper, and the chapter
        credited the one with the other's words (ai-products, 2026-12-24). An author's name is no sign of the
        paper: slides that cite Griewank (1992) were kept as it (checkpointing, 2026-12-28), the only one of
        255 PDFs the name had saved."""
        start = text[: cls.OPENING].lower()
        words = set(re.findall(r"[a-z0-9]+", start))
        if len(words) < cls.LEGIBLE or cls.letters(paper.title) in cls.letters(start):
            return False
        wanted = {w for w in re.findall(r"[a-z0-9]+", paper.title.lower()) if len(w) > 2}
        return len(wanted & words) < cls.OTHER * len(wanted)

    def refreshed(self, files: Sequence[tuple[str, str]]) -> "ReadingFolder":
        """With each paper's file as found among (name, text) of the folder's documents: files known by name
        first, so a page that names another file's paper near its top can't take it by coming first
        alphabetically (the Lean community homepage took the textbook's record, 2026-11-21)."""
        held: dict[str, str] = {}
        names = {name for name, _ in files}
        for f in self.papers:
            if f.file is not None and f.file in names and f.file not in held.values():
                held[f.paper.id] = f.file
        for name, text in files:
            if name in held.values():
                continue
            found = self.match(name, text)
            if found is not None and found.paper.id not in held:
                held[found.paper.id] = name
        papers = tuple(f.model_copy(update={"file": held.get(f.paper.id)}) for f in self.papers)
        return self.model_copy(update={"papers": papers})

    def marked(self, file: str, removed: bool) -> "ReadingFolder":
        """The paper held by the file marked removed by the user, or put back: listed as removed, not as one
        to download by hand."""
        papers: list[Found] = []
        for f in self.papers:
            if removed and f.file == file:
                f = f.model_copy(update={"file": None, "removed": file})
            elif not removed and f.removed == file:
                f = f.model_copy(update={"file": file, "removed": None})
            papers.append(f)
        return self.model_copy(update={"papers": tuple(papers)})

    @staticmethod
    def letters(text: str) -> str:
        """Lower-case letters and digits only: a title broken over lines or hyphenated still matches."""
        return re.sub(r"[^a-z0-9]", "", text.lower()) or "-"

    def render(self) -> str:
        lines = [
            "# Sources",
            "",
        ]  # not the topic: a whole brief as a heading went unread (the user, 2026-12-11)
        for n, f in enumerate(self.papers, 1):
            authors = ", ".join(f.paper.authors[:3]) + (" et al." if len(f.paper.authors) > 3 else "")
            where = f.paper.venue or f.paper.id
            state = f"`{f.file}`" if f.file is not None else "**not here yet**"
            if f.removed is not None:
                state = "**removed by you**"
            standing = f" ({f.paper.standing})" if f.paper.standing else ""
            year = f.paper.year or "n.d."  # a page with no date
            short = f.file is not None and f.words is not None and f.words < Originals.THIN
            size = f" (only {f.words} words: a summary or an abstract)" if short else ""
            lines.append(f"{n}. **{f.paper.title}** ({authors}, {year}), {where}{standing}: {state}{size}.")
            lines.append(f"   {f.why}" + (f" Covers: {f.covers}" if f.covers else ""))
        if self.progress:  # checked against the sources' text: covered only with a quoted passage
            rounds = len(self.progress) - 1
            plural = "s" if rounds != 1 else ""
            later = f", {self.progress[-1]} after {rounds} more round{plural}" if rounds else ""
            first = f"{self.progress[0]} of {len(self.threads)} after the first search"
            lines += ["", f"**Threads covered by a quoted passage:** {first}{later}."]
            lines += [
                f'- {c.thread}: `{c.file}`, "{c.quote}"'
                + (f" **Weak evidence: {c.weak}.**" if c.weak else "")
                for c in self.answered
            ]
            uncovered = [t for t in self.threads if all(c.thread != t for c in self.answered)]
        else:
            uncovered = [t for t in self.threads if all(f.covers != t for f in self.papers)]
        if uncovered:
            lines += ["", "**Threads no source covers:** " + "; ".join(uncovered)]
        for r in self.rounds:
            if r.by != SearchRound.FINDER:
                searched = "; ".join(dict.fromkeys((*r.queries, *r.titles)))
                added = ", ".join(f"`{a}`" for a in r.added) or "nothing new"
                lines += ["", f"**Searched for {r.by}:** {searched}. Added: {added}."]
        missing = [f for f in self.papers if f.file is None and f.removed is None]
        if missing:
            lines += [
                "",
                "**Download these by hand** (the publisher refused a program); any file name works:",
                "",
            ]
            for f in missing:
                links = [f.paper.free, *f.paper.pdfs, f.paper.page]  # the free copy first
                listed = ", ".join(dict.fromkeys(link for link in links if link)) or "(no link known)"
                note = " (bronze: free only if the publisher allows it)" if f.paper.access == "bronze" else ""
                lines.append(f"- {f.paper.title}{note}: {listed}")
        return "\n".join(lines) + "\n"


class PaperFinder:
    """The queries are run on the search service and each known title is looked up there (kept only if
    found); the picked ids are checked against the candidates (an id not among them is dropped) and their
    PDFs downloaded.

    Then, when the plan listed threads, the search goes on until they are covered (2026-11-14,
    docs/design/web-research.md): a check reads the downloaded sources and names, for each thread, the source
    and the passage that answer it, a passage plain code finds in that source; for the threads none answers it
    writes narrower queries, whose new results are picked from for those threads only. It stops when every
    thread is covered, when two rounds running cover no new thread, or after ROUNDS rounds (a ceiling on
    cost, not the plan: a search still covering threads goes on)."""

    QUERY = """\
You plan a search for the sources of a tutorial or guide on the topic given, for the reader described. First
list the threads the document must cover, as the questions this reader needs answered (for a field: its
foundations, the main competing ideas or methods, the evidence for them; for a place: getting there, getting
around, what to see, when to go, what it costs, its history and art); when a brief is given, every part of it
is a thread of its own, except the document's own conclusions (what the cases have in common, the lessons
to draw), which the writer draws from the sources and no search finds. Then write the number of short keyword
queries asked for, so that every thread has at least one. Search ranks by matching words, not importance, so
also list the exact titles of the well-known papers or articles on the topic that you are sure of: each is
looked up, and kept only if found. When threads are given, the user approved them: they are the threads,
word for word; list them as they are and write the queries for them."""

    PICK = """\
You choose the papers a tutorial on the topic will be written from, for the reader described, from the
candidates found. Pick the number asked for that together teach the topic: the papers that introduced the key
ideas, the main competing approaches, and the evidence comparing them. Prefer papers that build on one
another, and influential original work (times cited, where given, is a hint) over small variations; a good
review may anchor the set. When threads are listed, the picks must cover every one of them between them: say
which thread each answers, by its number. For a web page, say what kind of publisher its site is, and prefer
official and institutional sites where a thread has them: a ticket seller's or a blogger's page only where
nothing better covers its thread. Use only ids from the candidates. Order them as a reader should meet them,
and say in one sentence what each adds. When the user asked for something to be searched, pick first the
candidates that answer what they asked; pick none that don't fit the topic, even if fewer than asked."""

    COVER = """\
You check which of the threads a document must cover are answered by the sources found so far, for the reader
described. For each thread, name the source that answers it and copy the passage that does, word for word (a
sentence or two). A passage answers a thread only if the document could be written from it: it gives what the
question asks for (the facts, figures, steps or evidence), and for a broad thread its substance, not one
general sentence about it. A source that only mentions the subject, or touches the thread in passing, doesn't
answer it: then say no source answers it. When none does, write one or two short search queries, narrower
than a first search, that would find a source that does, and the exact titles of well-known works that
answer it, if you are sure of them: papers and articles, and for recent events and practice the primary
source itself (the organization's own report, results page, standard or advisory, its title as published).
Search ranks by matching words, so a thread's canonical work is often found only by its title.

A thread can be answered and still rest on weak evidence: on an abstract or someone's summary where the work
itself exists, on one old study where the question is about today, or on a blog or a seller's page where
studies or the primary source exist. Then name the source and passage all the same, say in a few words why it
is weak, and write the queries and titles that would find the stronger source. Most threads a full study, an
official text or the makers' own documentation answers are not weak: don't ask for more where it wouldn't
change what the document can say."""

    QUERIES = 5
    PER_QUERY = 8
    KNOWN = 10
    TITLE_RESULTS = 3  # results offered for a named title no index has, searched as a query
    # known titles first, then each query's best, its second best and so on: the first queries' results filled
    # the list, and the last threads' were cut unseen. 2026-10-18: 80 full abstracts cost $0.15 on Sonnet
    CANDIDATES = 60
    ABSTRACT = 600  # characters of each abstract the picker reads
    # follow-up rounds at most, a ceiling: the search stops sooner when it stalls. It
    # was 2, and ai-security's 12 threads stopped at 6 covered while still rising; the rest added by hand
    ROUNDS = 4
    # rounds in a row that added sources and covered no new thread, before the search stops: after one, the
    # regulation run stopped with 7 of 10 threads open, having just added the laws themselves (2026-12-22)
    STALLED = 2
    PER_GAP = 2  # follow-up queries searched for each uncovered thread
    FOLLOW_UPS = 16  # follow-up queries in a round at most: PER_GAP for each of up to MORE threads
    MORE = 8  # sources added in a round at most: one for each uncovered thread (4 left ai-security's 6 gaps)
    # characters of each source the check reads, after its navigation: 4,000 showed web pages' share buttons
    # and PDFs' abstracts, so threads their sources answer counted as open and the search stalled
    # (principia-to-lean, moe-systems, 2026-11-22)
    EXCERPT = 12000
    # a line that is only links or images: a page's navigation, kept by the extract ("* [Twitter](...)")
    NAVIGATION: ClassVar[re.Pattern[str]] = re.compile(r"^[\s*#>|-]*(?:!?\[[^\]]*\]\([^)]*\)[\s|*,-]*)+$")
    MIN_QUOTE = 20  # characters; a shorter passage matches too easily to show a thread is answered
    # a link in Markdown or a bare address: a quote that is one answers nothing, it points to a page that may
    # (prompt-engineering, 2026-12-12: the reasoning-models question "covered" by a blog's link to a report)
    LINK: ClassVar[re.Pattern[str]] = re.compile(r"!?\[[^\]]*\]\([^)]*\)?|https?://\S+")

    def __init__(
        self,
        worker: Worker,
        search: PaperSearch,
        queries: int | None = None,
        brief: str = "",
        *,
        reader: TextReader,
        threads: Sequence[str] = (),
        originals: Originals | None = None,
    ) -> None:
        self._originals = originals  # what finds the work behind a thin or refused source; None: not looked
        self._given = tuple(threads)  # the questions the user approved; the plan lists its own when none
        self._brief = brief  # the user's own brief: the plan and the picks cover all of it
        self._worker = worker
        self._search = search
        self._reader = reader  # a downloaded source's text, for the coverage check
        self._queries = queries or self.QUERIES
        self._found: dict[str, Candidate] = {}  # every candidate as found, PDF links included
        self._picked: set[str] = set()  # the ids of those picked, downloaded or not
        self._threads: tuple[str, ...] = ()  # the threads the query plan listed, for the picker to cover
        self._stronger: dict[str, FollowUp] = {}  # what would answer a thread on stronger evidence
        self._held: set[str] = set()  # the titles of the works downloaded, in letters only

    async def plan(self, topic: str, know: str) -> SearchQueries:
        """The threads the document must cover, and the queries and known titles that search for them."""
        return await self._worker.run(
            self.QUERY,
            QueryRequest(
                topic=topic, reader_knows=know, queries=self._queries, brief=self._brief, threads=self._given
            ),
            SearchQueries,
        )

    async def candidates(self, topic: str, know: str) -> list[Candidate]:
        planned = await self.plan(topic, know)
        self._threads = self._given or tuple(planned.threads)
        found = self._found
        for title in planned.known[: self.KNOWN]:
            known = await asyncio.to_thread(self._search.titled, title)
            if known is not None:
                self.add(found, known)
        for candidate in await self.ranked(planned.queries[: self._queries]):
            self.add(found, candidate)
        return list(found.values())[: self.CANDIDATES]

    async def searched(self, follow: FollowUp) -> list[Candidate]:
        """The candidates the follow-up titles and queries find that no earlier search found, and the works
        named by title that one did but nobody picked. Until 2026-12-25 those were left out unsaid: the bf16
        study and Gupta's on stochastic rounding, named twice each for a gap (numerical-computing)."""
        new: dict[str, Candidate] = {}
        for title in list(dict.fromkeys(follow.known))[: self.KNOWN]:
            known = await asyncio.to_thread(self._search.titled, title)
            if known is not None:
                earlier = self.earlier(known)
                if earlier is None:
                    self.add(new, known)
                elif earlier.id not in self._picked:
                    new[earlier.id] = earlier
                continue
            # No index has it: a report, a results page or a standard, not a paper (ai-security, 2026-12-11:
            # the OWASP Top 10 2025 and DARPA's AIxCC results were named, dropped, and added by hand); the
            # title is searched, and its first few results offered
            for candidate in await asyncio.to_thread(self._search.search, title, self.TITLE_RESULTS):
                self.add(new, candidate)
        for candidate in await self.ranked(list(dict.fromkeys(follow.queries))[: self.FOLLOW_UPS]):
            self.add(new, candidate)
        self._found.update(new)
        return list(new.values())[: self.CANDIDATES]

    async def ranked(self, queries: Sequence[str]) -> list[Candidate]:
        """The queries' results, every query's first before any one's second."""
        results = [await asyncio.to_thread(self._search.search, q, self.PER_QUERY) for q in queries]
        return [c for rank in itertools.zip_longest(*results) for c in rank if c is not None]

    @staticmethod
    def same(one: Candidate, other: Candidate) -> bool:
        """Whether two candidates are one work: by id, by a PDF link, or, where an index gave one of them, by
        the whole title. Two pages of one title may be two pages."""
        if one.id == other.id or set(one.pdfs) & set(other.pdfs):
            return True
        words = Fetching.words(one.title)
        indexed = not (one.site and other.site)
        return indexed and len(words) >= 4 and words == Fetching.words(other.title)

    def add(self, found: dict[str, Candidate], candidate: Candidate) -> None:
        """A candidate kept unless found before: a paper looked up by its title on
        arXiv is the same paper as a web result for its arXiv page, under another id."""
        if self.earlier(candidate) is not None or any(self.same(candidate, c) for c in found.values()):
            return
        found[candidate.id] = candidate

    def earlier(self, candidate: Candidate) -> Candidate | None:
        """The same work as an earlier search found it."""
        return next((c for c in self._found.values() if self.same(candidate, c)), None)

    def shown(self, candidates: Sequence[Candidate]) -> tuple[Candidate, ...]:
        """As the picker sees them: abstracts cut, no links. Picked whether or not they download (2026-10-18:
        about 30% of OpenAlex's links let a program download, and the essential papers are often the refused
        ones); the user fetches the rest by hand."""
        return tuple(
            c.model_copy(update={"abstract": c.abstract[: self.ABSTRACT], "pdfs": (), "page": "", "free": ""})
            for c in candidates
        )

    @classmethod
    def readable(cls, text: str) -> str:
        """A source's text without its navigation lines, its whitespace collapsed."""
        kept = (line for line in text.splitlines() if not cls.NAVIGATION.match(line))
        return " ".join(" ".join(kept).split())

    def numbered(self) -> tuple[Thread, ...]:
        return tuple(Thread(number=n, question=t) for n, t in enumerate(self._threads, 1))

    async def pick(
        self,
        topic: str,
        know: str,
        papers: int,
        candidates: Sequence[Candidate],
        threads: tuple[Thread, ...] | None = None,
        asked: tuple[str, ...] = (),
    ) -> list[Found]:
        """`threads`: those the picks must cover; all of them unless given (a follow-up round: the gaps).
        `asked`: what a person asked to search for, answered first."""
        request = PickRequest(
            topic=topic,
            reader_knows=know,
            papers=papers,
            brief=self._brief,
            threads=self.numbered() if threads is None else threads,
            asked=asked,
            candidates=self.shown(candidates),
        )
        chosen = await self._worker.run(self.PICK, request, ReadingList)
        known = {c.id: self._found.get(c.id, c) for c in candidates}
        picked: list[Found] = []
        for paper in chosen.papers:
            name = re.sub(r"v\d+$", "", paper.id.strip())
            if name in known and all(f.paper.id != name for f in picked):  # an invented id is dropped
                held = known[name]
                if paper.standing is not None:
                    held = held.model_copy(update={"standing": paper.standing})
                covers = self.thread(paper.covers)
                picked.append(Found(paper=held, why=paper.why, covers=covers, file=None))
        self._picked |= {f.paper.id for f in picked[:papers]}
        return picked[:papers]

    def thread(self, number: int | None) -> str:
        """The question a pick's thread number names; empty for none, or a number not listed. Picks named
        threads in their own words until 2026-11-12, which never equalled the plan's, so every thread was
        reported uncovered."""
        if number is None or not 1 <= number <= len(self._threads):
            return ""
        return self._threads[number - 1]

    async def check(
        self, topic: str, know: str, picked: Sequence[Found], out: Path, done: Sequence[str] = ()
    ) -> tuple[tuple[CoveredThread, ...], FollowUp]:
        """The threads the downloaded sources answer, each with a passage found in its source, and the
        follow-up titles and queries for the rest. `done`: threads answered at an earlier check, kept
        anyway, so each source's excerpt is spent on the others."""
        texts: dict[str, str] = {}
        for found in picked:
            if found.file is not None:
                try:
                    texts[found.file] = await asyncio.to_thread(self._reader.read, out / found.file)
                except (OSError, RuntimeError):  # a file that gives no text answers nothing
                    continue
        papers = {f.file: f.paper for f in picked}
        still = [t for t in self._threads if t not in done] or list(self._threads)
        excerpt = ThreadExcerpt(self.EXCERPT)
        request = CoverageRequest(
            topic=topic,
            reader_knows=know,
            brief=self._brief,
            threads=self.numbered(),
            sources=tuple(
                SourceExcerpt(
                    file=file,
                    title=papers[file].title,
                    year=papers[file].year or None,
                    words=len(text.split()),
                    text=excerpt.excerpt(text, still),
                )
                for file, text in texts.items()
            ),
        )
        answered = await self._worker.run(self.COVER, request, Coverage)
        covered: list[CoveredThread] = []
        queries: list[str] = []
        known: list[str] = []
        for answer in answered.threads:
            question = self.thread(answer.thread)
            if not question or any(c.thread == question for c in covered):
                continue
            quote = " ".join(answer.quote.split())
            if (
                answer.file in texts
                and len(self.LINK.sub("", quote).strip(" .,;:-[]()")) >= self.MIN_QUOTE
                and quote in " ".join(texts[answer.file].split())
            ):
                weak = " ".join(answer.weak.split())
                covered.append(CoveredThread(thread=question, file=answer.file, quote=quote, weak=weak))
                self._stronger.pop(question, None)
                if weak:
                    self._stronger[question] = FollowUp(
                        queries=tuple(answer.queries[: self.PER_GAP]),
                        known=tuple(answer.known[: self.PER_GAP]),
                    )
            else:
                queries += answer.queries[: self.PER_GAP]
                known += answer.known[: self.PER_GAP]
        ranked = tuple(sorted(covered, key=lambda c: self._threads.index(c.thread)))
        return ranked, FollowUp(queries=tuple(queries), known=tuple(known))

    async def download(self, picked: Sequence[Found], out: Path) -> list[Found]:
        out.mkdir(parents=True, exist_ok=True)
        done: list[Found] = []
        for found in picked:
            try:
                await asyncio.to_thread(self._search.download, found.paper, out / found.paper.download_name)
            except OSError:
                done.append(await self.whole(found, out))  # else the user fetches it by hand
                continue
            file = out / found.paper.download_name
            if found.paper.kind == "pdf" and await self.another(found.paper, file):
                file.unlink()
                done.append(await self.whole(found, out))  # as if refused: another copy, or the user's
                continue
            # below its title and address, as TavilySearch.download writes it
            text = file.read_text().partition("\n\n")[2] if found.paper.kind == "txt" else ""
            # its own title first: the catalogue knows a paper by it
            paper = WebPage.retitled(found.paper, text) if text else found.paper
            described = await asyncio.to_thread(self._search.described, paper)
            if text:
                described = WebPage.quoted(described, text)
            found = found.model_copy(update={"paper": described, "file": file.name})
            done.append(await self.whole(found, out))
        return done

    async def another(self, paper: Candidate, file: Path) -> bool:
        try:
            return ReadingFolder.another(paper, await asyncio.to_thread(self._reader.read, file))
        except (OSError, RuntimeError):  # unreadable: nothing says it is another paper
            return False

    async def whole(self, found: Found, out: Path) -> Found:
        """The source with the length of its text, or the work itself in its place when the source is thin
        or was refused and the work is found elsewhere (unless the run holds that work already)."""
        if self._originals is not None:
            better = await asyncio.to_thread(self._originals.of, found.paper, out, found.file)
            if better is not None:
                work, file = better
                if ReadingFolder.letters(work.title) in self._held:
                    (out / file).unlink(missing_ok=True)
                else:
                    if found.file is not None:
                        (out / found.file).unlink(missing_ok=True)
                    found = found.model_copy(update={"paper": work, "file": file})
        if found.file is None:
            return found
        self._held.add(ReadingFolder.letters(found.paper.title))
        try:
            text = await asyncio.to_thread(self._reader.read, out / found.file)
        except (OSError, RuntimeError):
            return found
        return found.model_copy(update={"words": len(text.split())})

    async def find(self, topic: str, know: str, papers: int, out: Path) -> ReadingFolder:
        """Searches, picks and downloads into `out`, searches on for the threads not yet covered, and writes
        the reading list there."""
        picked = await self.download(
            await self.pick(topic, know, papers, await self.candidates(topic, know)), out
        )
        covered: tuple[CoveredThread, ...] = ()
        progress: list[int] = []
        rounds: list[SearchRound] = []
        strengthened: set[str] = set()  # threads on weak evidence, searched for once more
        for round in range(self.ROUNDS + 1) if self._threads else ():
            strong = [c.thread for c in covered if not c.weak]
            checked, follow = await self.check(topic, know, picked, out, strong)
            covered = self.kept(covered, checked)
            progress.append(len(covered))
            stalled = len(progress) > self.STALLED and progress[-1] <= progress[-1 - self.STALLED]
            if stalled or round == self.ROUNDS:
                break
            weak = {c.thread for c in covered if c.weak and c.thread in self._stronger} - strengthened
            held = {c.thread for c in covered} - weak
            gaps = tuple(t for t in self.numbered() if t.question not in held)
            if not gaps:
                break
            strengthened |= weak
            for thread in sorted(weak, key=self._threads.index):
                follow = follow.also(self._stronger[thread])
            more = await self.searched(follow)
            extra = await self.pick(topic, know, min(len(gaps), self.MORE), more, gaps) if more else []
            added = await self.download(extra, out) if extra else []
            rounds.append(self.round(SearchRound.FINDER, follow, added))
            if not extra:
                break
            picked += added
        folder = ReadingFolder(
            topic=topic,
            papers=tuple(picked),
            threads=self._threads,
            answered=covered,
            progress=tuple(progress),
            rounds=tuple(rounds),
        )
        folder.save(out)
        return folder

    ASKED: ClassVar[int] = 2  # sources picked for each line a person asked to search for

    async def more(
        self, topic: str, know: str, asked: Sequence[str], by: str, out: Path, check: bool = True
    ) -> ReadingFolder:
        """One more round for what a person asked at the sources pause (a topic in a few words, or a work's
        exact title): each line is looked up as a title and searched as a query, the new results picked
        from for what was asked, downloaded, and the threads checked again. Before 2026-12-17 Claude added
        such sources by hand during a run (goal 13: a hand step is a missing step). `check` false: the threads
        are left as they are, for a search one section's changes set off once the document is written."""
        folder = ReadingFolder.load(out) or ReadingFolder(topic=topic, papers=())
        self._threads = self._given or folder.threads
        for f in folder.papers:  # found before: not offered again
            self._found[f.paper.id] = f.paper
            self._picked.add(f.paper.id)
        lines = tuple(dict.fromkeys(" ".join(a.split()) for a in asked if a.strip()))
        follow = FollowUp(queries=lines, known=lines)
        new = await self.searched(follow)
        wanted = min(self.MORE, self.ASKED * len(lines))
        extra = await self.pick(topic, know, wanted, new, asked=lines) if new else []
        added = await self.download(extra, out) if extra else []
        picked = (*folder.papers, *added)
        here = {f.file for f in picked if f.file is not None}
        covered = tuple(c for c in folder.answered if c.file in here)  # not from a source removed since
        progress = folder.progress
        if check and self._threads and added:
            strong = [c.thread for c in covered if not c.weak]
            checked, _ = await self.check(topic, know, picked, out, strong)
            covered = self.kept(covered, checked)
            progress = (*progress, len(covered))
        updated = folder.model_copy(
            update={
                "papers": picked,
                "threads": self._threads,
                "answered": covered,
                "progress": progress,
                "rounds": (*folder.rounds, self.round(by, follow, added)),
            }
        )
        updated.save(out)
        return updated

    def kept(
        self, before: tuple[CoveredThread, ...], checked: tuple[CoveredThread, ...]
    ) -> tuple[CoveredThread, ...]:
        """The threads covered at any check, in the plan's order: each one's passage was found in its source
        by plain code, so a later check that misses it doesn't uncover it. The first passage found stays,
        but a strong one takes a weak one's place."""
        held = {c.thread: c for c in (*checked, *before)}
        held |= {c.thread: c for c in checked if not c.weak and held[c.thread].weak}
        return tuple(held[t] for t in self._threads if t in held)

    @staticmethod
    def round(by: str, follow: FollowUp, added: Sequence[Found]) -> SearchRound:
        return SearchRound(
            by=by,
            queries=follow.queries,
            titles=follow.known,
            added=tuple(f.file for f in added if f.file is not None),
        )
