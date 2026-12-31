"""Linux process-group integration coverage for the real worker launcher."""

import json
import logging
import os
import sys
import time
from pathlib import Path

import psutil
import pytest

from app.services.grammar_analyzer import GrammarAnalyzer


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux process-group integration tests")


FAKE_LANGUAGE_TOOL = r'''
import json
import os
import subprocess
import sys
import time

TRACE = os.environ["WRITEWISE_FAKE_LT_TRACE"]
MODE = os.environ["WRITEWISE_FAKE_LT_MODE"]

class LanguageTool:
    def __init__(self, language):
        child_code = "import ctypes,time; ctypes.CDLL(None).prctl(15,b'java',0,0,0); time.sleep(90)"
        self._server = subprocess.Popen([sys.executable, "-c", child_code])
        with open(TRACE, "w", encoding="utf-8") as stream:
            json.dump({
                "worker_pid": os.getpid(),
                "worker_pgid": os.getpgid(0),
                "java_pid": self._server.pid,
                "java_pgid": os.getpgid(self._server.pid),
            }, stream)
            stream.flush()
        if MODE == "init_hang":
            time.sleep(90)
        if MODE == "init_error":
            raise RuntimeError("simulated initialization failure")

    def check(self, text):
        if MODE == "check_hang":
            time.sleep(90)
        return []

    def close(self):
        if self._server.poll() is None:
            self._server.terminate()
        self._server.wait(timeout=3)
'''


def install_fake_language_tool(monkeypatch, tmp_path, mode):
    fake_package = tmp_path / "fake_package"
    fake_package.mkdir(exist_ok=True)
    if not fake_package.is_dir():
        raise NotADirectoryError(f"Expected fake package directory at {fake_package}")
    (fake_package / "language_tool_python.py").write_text(FAKE_LANGUAGE_TOOL, encoding="utf-8")
    backend_root = Path(__file__).resolve().parents[1]
    existing = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(fake_package), str(backend_root), existing])))
    trace_path = tmp_path / "process_group.json"
    monkeypatch.setenv("WRITEWISE_FAKE_LT_TRACE", str(trace_path))
    monkeypatch.setenv("WRITEWISE_FAKE_LT_MODE", mode)
    return trace_path


def test_fake_language_tool_helper_can_reinstall_in_same_tmp_path(monkeypatch, tmp_path):
    first_trace = install_fake_language_tool(monkeypatch, tmp_path, "init_hang")
    package_file = tmp_path / "fake_package" / "language_tool_python.py"
    package_file.write_text("stale contents", encoding="utf-8")

    second_trace = install_fake_language_tool(monkeypatch, tmp_path, "success")

    assert first_trace == second_trace
    assert package_file.read_text(encoding="utf-8") == FAKE_LANGUAGE_TOOL
    assert os.environ["WRITEWISE_FAKE_LT_MODE"] == "success"


def read_trace(path):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.02)
    pytest.fail("fake LanguageTool child did not write its process-group trace")


def assert_process_group_gone(pgid):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        live_members = []
        for process in psutil.process_iter(["pid", "status"]):
            try:
                if os.getpgid(process.info["pid"]) == pgid and process.info["status"] != psutil.STATUS_ZOMBIE:
                    live_members.append(process.info["pid"])
            except (ProcessLookupError, psutil.NoSuchProcess, PermissionError):
                continue
        if not live_members:
            return
        time.sleep(0.02)
    pytest.fail(f"orphan process-group members remain: {live_members}")


@linux_only
def test_linux_worker_emits_startup_diagnostics_and_java_child_shares_group(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="app.services.grammar_analyzer")
    trace_path = install_fake_language_tool(monkeypatch, tmp_path, "success")
    result = GrammarAnalyzer().analyze("A sentence.")
    trace = read_trace(trace_path)

    assert result["available"] is True
    assert result["errors"] == []
    assert trace["worker_pgid"] == trace["worker_pid"]
    assert trace["java_pgid"] == trace["worker_pgid"]
    logged = caplog.text
    for event in (
        "worker_started", "python_imports_completed", "cache_path_resolved",
        "cached_install_verified", "java_executable_located", "init_started",
        "language_tool_constructor_started", "language_tool_constructor_completed",
        "java_processes_collected", "check_started", "check_completed",
    ):
        assert f"event={event}," in logged
    assert "elapsed_ms" in logged
    assert_process_group_gone(trace["worker_pgid"])


@linux_only
def test_linux_initialization_failure_is_logged_and_process_group_is_cleaned(monkeypatch, tmp_path, caplog):
    trace_path = install_fake_language_tool(monkeypatch, tmp_path, "init_error")
    result = GrammarAnalyzer().analyze("PRIVATE USER TEXT")
    trace = read_trace(trace_path)

    assert result["available"] is False
    assert "LanguageTool constructor failed" in caplog.text
    assert "PRIVATE USER TEXT" not in caplog.text
    assert_process_group_gone(trace["worker_pgid"])


@linux_only
def test_linux_initialization_timeout_kills_group_and_releases_lock(monkeypatch, tmp_path):
    trace_path = install_fake_language_tool(monkeypatch, tmp_path, "init_hang")
    monkeypatch.setattr("app.services.grammar_analyzer.INITIALIZATION_TIMEOUT_SECONDS", 1.5)

    result = GrammarAnalyzer().analyze("A sentence.")
    trace = read_trace(trace_path)
    assert result["available"] is False
    assert_process_group_gone(trace["worker_pgid"])

    install_fake_language_tool(monkeypatch, tmp_path, "success")
    assert GrammarAnalyzer().analyze("A later sentence.")["available"] is True


@linux_only
def test_linux_check_timeout_kills_group_and_releases_lock(monkeypatch, tmp_path):
    trace_path = install_fake_language_tool(monkeypatch, tmp_path, "check_hang")
    monkeypatch.setattr("app.services.grammar_analyzer.CHECK_TIMEOUT_SECONDS", 1.5)

    result = GrammarAnalyzer().analyze("A sentence.")
    trace = read_trace(trace_path)
    assert result["available"] is False
    assert_process_group_gone(trace["worker_pgid"])

    install_fake_language_tool(monkeypatch, tmp_path, "success")
    assert GrammarAnalyzer().analyze("A later sentence.")["available"] is True
