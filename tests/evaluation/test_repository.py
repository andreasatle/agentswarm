from pathlib import Path

from agentswarm.evaluation.documents import DocumentImport, SourceText
from agentswarm.evaluation.repository import RepositorySources, Snapshot
from agentswarm.workspace.git import Git


class TestRepositorySources:
    @staticmethod
    def repository(tmp_path: Path) -> Path:
        git = Git()
        repo = tmp_path / "demo"
        (repo / "src" / "demo").mkdir(parents=True)
        (repo / "src" / "demo" / "parse.py").write_text("def parse(text):\n\n    return text\n")
        (repo / "README.md").write_text("# Demo\n")
        (repo / "src" / "demo" / "__init__.py").write_text("")
        (repo / "uv.lock").write_text("hash = 1\n")
        (repo / "logo.png").write_bytes(b"\x89PNG\0\xff")
        (repo / "big.txt").write_text("x" * (RepositorySources.MAX_BYTES + 1))
        git.run(repo, "init", "-q")
        git.run(repo, "add", ".")
        git.run(repo, "commit", "-qm", "first")
        return repo

    def test_each_text_file_becomes_a_numbered_source_beside_the_map(self, tmp_path: Path) -> None:
        sources = tmp_path / "sources"
        snapshot = RepositorySources(self.repository(tmp_path)).write(sources)
        assert snapshot.files == ("README.md", "src/demo/parse.py")
        assert snapshot.skipped == (
            "big.txt (over 100 kB)",
            "logo.png (binary)",
            "src/demo/__init__.py (empty)",
            "uv.lock (generated)",
        )
        parse = (sources / "parse.py in src-demo.md").read_text()
        assert parse.startswith(f"The file `src/demo/parse.py` at commit {snapshot.commit[:12]}, 3 lines.")
        assert "1 | def parse(text):\n2 |\n3 |     return text\n" in parse
        assert (
            "src/demo/parse.py (3 lines)\n  def parse  lines 1-3"
            in (sources / RepositorySources.MAP).read_text()
        )
        assert Snapshot.load(sources) == snapshot

    def test_the_document_import_takes_every_source_and_not_the_record(self, tmp_path: Path) -> None:
        sources = tmp_path / "sources"
        RepositorySources(self.repository(tmp_path)).write(sources)
        names = [p.name for p in DocumentImport.files([sources])]
        assert names == ["README.md.md", "parse.py in src-demo.md", RepositorySources.MAP]
        assert all(SourceText.read(sources / n) for n in names)  # plain text: nothing to convert
