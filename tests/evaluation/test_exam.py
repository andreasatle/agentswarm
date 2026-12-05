from pathlib import Path

from pydantic import BaseModel

from agentswarm.evaluation.exam import (
    Exam,
    QuestionerRequest,
    QuestionKind,
    Quote,
    RepositoryMemory,
    RepositoryQuestioner,
    TutorialExam,
    TutorialReading,
    TutorialScore,
    WrittenQuestion,
    WrittenQuestions,
)
from agentswarm.evaluation.questions import GradeAnswer, HiddenQuestions, ReaderAnswer
from agentswarm.llm.workers import FakeWorker, Step, Toolbox
from agentswarm.workspace.git import Git

PARSER = 'def loads(text):\n    """Parse a TOML document into a dict."""\n    return {}\n'


def answer(output: BaseModel) -> Step[BaseModel]:
    def step(toolbox: Toolbox | None) -> BaseModel:
        return output

    return step


def written(kind: QuestionKind, question: str, *evidence: Quote) -> WrittenQuestion:
    return WrittenQuestion(kind=kind, question=question, answer="call tomlparse.loads", evidence=evidence)


class TestRepositoryQuestioner:
    @staticmethod
    def repository(tmp_path: Path) -> Path:
        git = Git()
        repo = tmp_path / "tomlparse"
        (repo / "tests").mkdir(parents=True)
        (repo / "parser.py").write_text(PARSER)
        (repo / "tests" / "test_parser.py").write_text("def test_loads():\n    assert loads('') == {}\n")
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "first")):
            git.run(repo, *args)
        return repo

    async def test_keeps_only_questions_whose_quotes_are_in_their_files(self, tmp_path: Path) -> None:
        backed = Quote(file="parser.py", quote='"""Parse a TOML document into a dict."""')
        questions = WrittenQuestions(
            questions=(
                written(QuestionKind.USE, "How do I parse a TOML string?", backed),
                written(QuestionKind.USE, "how do I parse a TOML string?", backed),
                written(
                    QuestionKind.USE, "Does it write TOML?", Quote(file="parser.py", quote="def dumps(obj):")
                ),
                written(
                    QuestionKind.STRUCTURE, "Where is it?", Quote(file="docs/x.md", quote="the parser lives")
                ),
                written(QuestionKind.CHANGE, "What do I edit?", Quote(file="parser.py", quote="return")),
            )
        )
        worker = FakeWorker([answer(questions)])
        exam = await RepositoryQuestioner(worker).write(self.repository(tmp_path), "HEAD", "a developer", 5)
        assert [q.question for q in exam.kept] == ["How do I parse a TOML string?"]
        assert [d.split(" (")[1] for d in exam.dropped] == [
            "asked already)",
            "its quote isn't in parser.py)",
            "quotes docs/x.md, which isn't a file given)",
            "its quote from parser.py is too short to show anything)",
        ]
        sent = worker.calls[0][1]
        assert isinstance(sent, QuestionerRequest)
        assert [f.path for f in sent.files] == ["parser.py", "tests/test_parser.py"]  # tests last
        assert "parser.py (3 lines)\n  def loads  lines 1-3" in sent.map

    async def test_the_exam_is_saved_as_hidden_questions(self, tmp_path: Path) -> None:
        backed = Quote(file="parser.py", quote="def loads(text):")
        exam = Exam(
            repository="tomlparse",
            commit="a" * 40,
            kept=(written(QuestionKind.USE, "How do I parse?", backed),),
            dropped=(),
        )
        (question,) = HiddenQuestions(exam.save(tmp_path / "exam")).all()
        assert (question.id, question.paper, question.answers) == (
            "q01",
            "tomlparse",
            ("call tomlparse.loads",),
        )
        assert Exam.model_validate_json((tmp_path / "exam" / Exam.FILE).read_text()) == exam


class TestTutorialExam:
    async def test_questions_answered_without_the_tutorial_are_left_out_once(self, tmp_path: Path) -> None:
        exam = Exam(
            repository="tomlparse",
            commit="a" * 40,
            kept=(
                written(QuestionKind.USE, "How do I parse?", Quote(file="p.py", quote="def loads(text):")),
                written(
                    QuestionKind.INSTALL, "How do I install?", Quote(file="p.py", quote="def loads(text):")
                ),
            ),
            dropped=(),
        )
        questions = HiddenQuestions(exam.save(tmp_path / "exam"))
        tutorial = tmp_path / "TUTORIAL.md"
        tutorial.write_text("# Tutorial\n\nInstall with `uv sync`.\n")
        reader = FakeWorker(
            [
                answer(ReaderAnswer(found=True, answer="loads")),  # from memory: right, so left out
                answer(ReaderAnswer(found=False, answer="")),  # from memory: not known
                answer(ReaderAnswer(found=True, answer="uv sync")),  # from the tutorial
            ]
        )
        grader = FakeWorker([answer(GradeAnswer(reason="same", correct=True))] * 2)
        result = await TutorialExam(questions, TutorialScore(reader, grader, 1)).take(tutorial)
        assert (result.correct, len(result.outcomes), result.memorized) == (1, 1, ("q01",))
        assert isinstance(reader.calls[0][1], RepositoryMemory)
        read = reader.calls[2][1]
        assert isinstance(read, TutorialReading) and "uv sync" in read.document
        assert "tutorial" in TutorialScore.READ and "paper" not in TutorialScore.GRADE
        assert "1 of 1 questions answered correctly (1 left out" in result.render(questions.all())
