from pathlib import Path

from agentswarm.evaluation.baseline import BaselineRequest, BaselineTutorial, TutorialBaseline
from agentswarm.llm.workers import FakeWorker
from tests.evaluation.test_exam import TestRepositoryQuestioner, answer


class TestTutorialBaseline:
    async def test_one_call_sees_the_brief_and_the_files_the_exam_reads(self, tmp_path: Path) -> None:
        repo = TestRepositoryQuestioner.repository(tmp_path)
        worker = FakeWorker([answer(BaselineTutorial(markdown="# tomlparse\n\n```python\nprint(1)\n```  "))])
        text = await TutorialBaseline(worker).write(repo, "HEAD", "A tutorial on tomlparse, for a developer.")
        assert text == "# tomlparse\n\n```python\nprint(1)\n```\n"
        (call,) = worker.calls
        sent = call[1]
        assert isinstance(sent, BaselineRequest)
        assert sent.brief == "A tutorial on tomlparse, for a developer."
        assert [f.path for f in sent.files] == ["parser.py", "tests/test_parser.py"]  # as the questioner's
        assert "def loads" in sent.map
