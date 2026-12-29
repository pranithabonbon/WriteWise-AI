"""Isolated LanguageTool lifecycle tests; no Java process or download is started."""

import io
import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from app.services.grammar_analyzer import (
    GrammarAnalyzer,
    _AnalysisLock,
)
from app.services.writing_score_calculator import WritingScoreCalculator


def _line(event, **details):
    return json.dumps({"event": event, **details}) + "\n"


class FakeProcess:
    next_pid = 5000

    def __init__(self, _command, **_kwargs):
        self.pid = FakeProcess.next_pid
        FakeProcess.next_pid += 1
        self.stdin = io.StringIO()
        self.returncode = None
        self.lines = []
        self.block = threading.Event()
        self.stdout = self._stdout()

    def _stdout(self):
        for line in self.lines:
            yield line
        if self.block.is_set():
            self.block.wait()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            if timeout is None:
                raise AssertionError("test worker unexpectedly waited forever")
            raise __import__("subprocess").TimeoutExpired("fake-worker", timeout)
        return self.returncode


def install_success_worker(monkeypatch, result=None):
    payload = result or {
        "available": True,
        "error_count": 1,
        "possible_error_count": 0,
        "style_suggestion_count": 0,
        "ignored_name_or_term_count": 0,
        "errors": [{"rule_id": "TEST_RULE"}],
        "message": "Grammar check completed.",
    }

    def create(_command, **kwargs):
        process = FakeProcess(_command, **kwargs)
        process.lines = [
            _line("init_started"),
            _line("init_completed", duration_ms=12, java_processes=[{"pid": 7001, "status": "running"}]),
            _line("check_started"),
            _line("check_completed", duration_ms=8, result=payload),
            _line("worker_done", java_exit_status={"available": True, "pid": 7001, "exit_code": 0}),
        ]
        process.returncode = 0
        process.stdout = iter(process.lines)
        return process

    monkeypatch.setattr("app.services.grammar_analyzer.subprocess.Popen", create)
    return payload


def test_successful_grammar_analysis_preserves_response_fields(monkeypatch):
    expected = install_success_worker(monkeypatch)
    monkeypatch.setattr(GrammarAnalyzer, "_terminate_worker", staticmethod(lambda _process: None))
    result = GrammarAnalyzer().analyze("A sentence.")

    assert result == expected
    assert set(result) == {
        "available", "error_count", "possible_error_count", "style_suggestion_count",
        "ignored_name_or_term_count", "errors", "message",
    }


@pytest.mark.parametrize("stage", ["initialization", "check"])
def test_timeout_returns_unavailable_and_terminates_worker(monkeypatch, stage):
    monkeypatch.setattr("app.services.grammar_analyzer.INITIALIZATION_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr("app.services.grammar_analyzer.CHECK_TIMEOUT_SECONDS", 0.03)
    process_holder = []

    def create(command, **kwargs):
        process = FakeProcess(command, **kwargs)
        if stage == "check":
            process.lines = [_line("init_completed", java_processes=[{"pid": 8081}])]
        process.block.set()
        process_holder.append(process)
        return process

    def terminate(process):
        if process.returncode is None:
            process.returncode = -9

    monkeypatch.setattr("app.services.grammar_analyzer.subprocess.Popen", create)
    monkeypatch.setattr(GrammarAnalyzer, "_terminate_worker", staticmethod(terminate))
    result = GrammarAnalyzer().analyze("A sentence.")

    assert result["available"] is False
    assert result["error_count"] is None
    assert process_holder[0].returncode == -9


def test_concurrent_request_returns_unavailable_without_starting_second_worker(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def blocked(self, _text):
        calls.append(True)
        entered.set()
        release.wait(2)
        return {"available": True, "errors": []}

    monkeypatch.setattr(GrammarAnalyzer, "_run_worker", blocked)
    analyzer = GrammarAnalyzer()
    first_result = []
    first = threading.Thread(target=lambda: first_result.append(analyzer.analyze("first")))
    first.start()
    assert entered.wait(1)

    second = analyzer.analyze("second")
    assert second["available"] is False
    assert calls == [True]

    release.set()
    first.join(2)
    assert first_result == [{"available": True, "errors": []}]


def test_unexpected_worker_exit_returns_unavailable_and_runs_cleanup(monkeypatch):
    process_holder = []

    def create(command, **kwargs):
        process = FakeProcess(command, **kwargs)
        process.returncode = 17
        process_holder.append(process)
        return process

    cleaned = []
    monkeypatch.setattr("app.services.grammar_analyzer.subprocess.Popen", create)
    monkeypatch.setattr(GrammarAnalyzer, "_terminate_worker", staticmethod(lambda process: cleaned.append(process.pid)))
    result = GrammarAnalyzer().analyze("A sentence.")

    assert result["available"] is False
    assert cleaned == [process_holder[0].pid]


def test_lock_is_released_after_timeout_or_exception(monkeypatch):
    calls = []

    def fail_once(self, _text):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("simulated worker error")
        return {"available": True, "errors": []}

    monkeypatch.setattr(GrammarAnalyzer, "_run_worker", fail_once)
    analyzer = GrammarAnalyzer()
    assert analyzer.analyze("first")["available"] is False
    assert analyzer.analyze("second")["available"] is True
    assert calls == [True, True]


def test_lock_is_released_after_worker_timeout(monkeypatch):
    monkeypatch.setattr("app.services.grammar_analyzer.INITIALIZATION_TIMEOUT_SECONDS", 0.02)
    created = []

    def create(command, **kwargs):
        process = FakeProcess(command, **kwargs)
        if not created:
            process.block.set()
        else:
            process.lines = [
                _line("init_completed", java_processes=[]),
                _line("check_completed", result={"available": True, "errors": []}),
                _line("worker_done", java_exit_status={"available": False}),
            ]
            process.stdout = iter(process.lines)
            process.returncode = 0
        created.append(process)
        return process

    def terminate(process):
        if process.returncode is None:
            process.returncode = -9

    monkeypatch.setattr("app.services.grammar_analyzer.subprocess.Popen", create)
    monkeypatch.setattr(GrammarAnalyzer, "_terminate_worker", staticmethod(terminate))
    analyzer = GrammarAnalyzer()

    assert analyzer.analyze("first")["available"] is False
    assert analyzer.analyze("second")["available"] is True
    assert len(created) == 2


def test_os_lock_is_nonblocking_and_released():
    first = _AnalysisLock()
    second = _AnalysisLock()
    assert first.acquire() is True
    try:
        assert second.acquire() is False
    finally:
        first.release()
    assert second.acquire() is True
    second.release()


def test_os_lock_excludes_a_separate_process():
    code = (
        "from app.services.grammar_analyzer import _AnalysisLock; "
        "lock = _AnalysisLock(); acquired = lock.acquire(); "
        "print(acquired); lock.release() if acquired else None"
    )
    first = _AnalysisLock()
    assert first.acquire() is True
    try:
        blocked = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert blocked.stdout.strip() == "False"
    finally:
        first.release()
    released = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert released.stdout.strip() == "True"


def test_worker_match_conversion_keeps_classification_fields(monkeypatch):
    from app.services.grammar_worker import _serialize_match

    match = SimpleNamespace(
        message="Verb agreement", ruleId="AGREEMENT", category="Grammar",
        ruleIssueType="grammar", offset=4, errorLength=2,
        context="She go", replacements=["goes"],
    )
    result = _serialize_match(match, "She go", GrammarAnalyzer)

    assert result["classification"] == "grammar_error"
    assert result["matched_text"] == "go"
    assert result["suggestions"] == ["goes"]


def test_worker_conversion_preserves_spelling_style_and_technical_term_rules():
    from app.services.grammar_worker import _serialize_match

    def match(text, issue_type, category, offset=0):
        return SimpleNamespace(
            message="Review this", ruleId="RULE", category=category,
            ruleIssueType=issue_type, offset=offset, errorLength=len(text),
            context=text, replacements=["suggestion"],
        )

    assert _serialize_match(match("Kubernetes", "misspelling", "Typos"), "Kubernetes", GrammarAnalyzer) is None
    typo = _serialize_match(match("teh", "misspelling", "Typos"), "teh", GrammarAnalyzer)
    style = _serialize_match(match("word", "style", "Style"), "word", GrammarAnalyzer)
    assert typo["classification"] == "possible_error"
    assert style["classification"] == "style_suggestion"


def test_language_tool_cache_configuration_uses_built_install(monkeypatch, tmp_path):
    from app.services.grammar_worker import _configure_language_tool_cache

    cache = tmp_path / "lt-cache"
    install = cache / "LanguageTool-6.9-SNAPSHOT"
    install.mkdir(parents=True)
    monkeypatch.setenv("LTP_PATH", str(cache))
    monkeypatch.delenv("LTP_JAR_DIR_PATH", raising=False)
    monkeypatch.delenv("WRITEWISE_LANGUAGETOOL_JAR_DIR", raising=False)

    _configure_language_tool_cache()

    assert os.environ["LTP_JAR_DIR_PATH"] == str(install)


def test_worker_install_verification_reports_jar_and_embedded_language_resources(tmp_path):
    import zipfile
    from app.services.grammar_worker import _verify_install

    install = tmp_path / "LanguageTool-test"
    install.mkdir()
    jar = install / "languagetool-server.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr("org/languagetool/resource/en/test.txt", "resource")

    resolved_jar, jar_exists, resources_exist = _verify_install(install)

    assert resolved_jar == jar
    assert jar_exists is True
    assert resources_exist is True


def test_professional_and_academic_scores_do_not_combine_readability_or_complexity():
    calculator = WritingScoreCalculator()
    inputs = {
        "grammar": {"available": True, "error_count": 1},
        "readability": {"flesch_reading_ease": 10},
        "vocabulary": {"vocabulary_score": 20},
        "sentence_complexity": {"complexity_score": 90},
    }
    for context in ("Professional", "Academic"):
        score = calculator.calculate(**inputs, context=context)
        assert score["writing_score"] is None
        assert score["grade"] == "Not scored"
        assert score["score_scope"] == "component_estimates_only"


def test_unavailable_grammar_does_not_break_other_analysis_scores():
    score = WritingScoreCalculator().calculate(
        grammar={"available": False, "error_count": None},
        readability={"flesch_reading_ease": 80},
        vocabulary={"vocabulary_score": 70},
        sentence_complexity={"complexity_score": 40},
    )

    assert score["component_scores"]["grammar"] is None
    assert score["writing_score"] == 71.67
    assert "without grammar analysis" in score["message"]
