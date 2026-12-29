"""Grammar analysis isolated from the web worker process."""

import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil
from flask import current_app, has_app_context

if os.name == "nt":
    import msvcrt

from app.utils.writing_contexts import WRITING_CONTEXTS

logger = logging.getLogger(__name__)

INITIALIZATION_TIMEOUT_SECONDS = 20
CHECK_TIMEOUT_SECONDS = 25
TERMINATION_GRACE_SECONDS = 3
LOCK_PATH = Path(tempfile.gettempdir()) / "writewise-ai-languagetool.lock"
_thread_lock = threading.Lock()

TECHNICAL_TERMS = {
    "anthropic", "api", "cuda", "docker", "flask", "gemini", "graphql",
    "http", "https", "javascript", "jwt", "kafka", "kubernetes",
    "languagetool", "mongodb", "nltk", "nginx", "oauth", "pymongo",
    "pymupdf", "postgresql", "python", "react", "redis", "rest", "sqlite",
    "textstat", "typescript", "vite", "writewise",
}


def unavailable_result(message="Grammar checking is unavailable right now. Other writing analysis results are still available."):
    return {
        "available": False,
        "error_count": None,
        "possible_error_count": 0,
        "style_suggestion_count": 0,
        "ignored_name_or_term_count": 0,
        "errors": [],
        "message": message,
    }


class _AnalysisLock:
    """Nonblocking thread and OS lock (flock on Linux, byte lock on Windows)."""

    def __init__(self):
        self._file = None
        self._thread_acquired = False

    def acquire(self):
        if not _thread_lock.acquire(blocking=False):
            return False
        self._thread_acquired = True
        try:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            self._file = LOCK_PATH.open("a+b")
            if os.name == "nt":
                self._file.seek(0, os.SEEK_END)
                if self._file.tell() == 0:
                    self._file.write(b"\0")
                    self._file.flush()
                self._file.seek(0)
                try:
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    self.release()
                    return False
            else:
                import fcntl
                try:
                    fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.release()
                    return False
            return True
        except Exception:
            self.release()
            raise

    def release(self):
        try:
            if self._file is not None:
                try:
                    if os.name == "nt":
                        self._file.seek(0)
                        msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                self._file.close()
                self._file = None
        finally:
            if self._thread_acquired:
                _thread_lock.release()
                self._thread_acquired = False


class GrammarAnalyzer:
    """Run LanguageTool in a bounded, disposable worker process."""

    def __init__(self, language="en-US"):
        self.language = language

    def analyze(self, text, context="General"):
        if not isinstance(text, str):
            raise TypeError("Text must be a string.")
        if not text.strip():
            return {
                "available": True,
                "error_count": 0,
                "possible_error_count": 0,
                "style_suggestion_count": 0,
                "ignored_name_or_term_count": 0,
                "errors": [],
                "message": "No text provided for analysis.",
            }
        if context not in WRITING_CONTEXTS:
            raise ValueError("Unsupported writing context.")

        if has_app_context():
            engine = current_app.config.get("GRAMMAR_ENGINE", "languagetool")
            if engine == "gemini":
                try:
                    from app.services.gemini_grammar import check
                    return check(text, current_app.config, self._likely_name_or_technical_term)
                except Exception as error:
                    code = getattr(error, "code", None)
                    logger.error("Gemini grammar failed (exception_type=%s, status=%s)",
                                 type(error).__name__, code if isinstance(code, int) else None)
                    return unavailable_result()
            if engine != "languagetool":
                logger.error("Unsupported GRAMMAR_ENGINE")
                return unavailable_result()

        guard = _AnalysisLock()
        try:
            acquired = guard.acquire()
        except OSError as error:
            logger.error("LanguageTool lock failed (errno=%s)", error.errno)
            return unavailable_result()
        if not acquired:
            logger.warning("LanguageTool worker busy; returning grammar unavailable")
            return unavailable_result()

        try:
            return self._run_worker(text)
        except Exception as error:
            logger.error("LanguageTool worker failed unexpectedly (%s)", type(error).__name__)
            return unavailable_result()
        finally:
            guard.release()

    def _run_worker(self, text):
        command = [sys.executable, "-m", "app.services.grammar_worker"]
        creation_options = {"start_new_session": True} if os.name == "posix" else {
            "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        }
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            **creation_options,
        )
        events = queue.Queue()

        def read_events():
            try:
                for line in process.stdout:
                    events.put(line)
            finally:
                events.put(None)

        threading.Thread(target=read_events, daemon=True).start()
        stage = "initialization"
        deadline = time.monotonic() + INITIALIZATION_TIMEOUT_SECONDS
        java_pids = []
        observed_java_pids = set()
        final_result = None
        try:
            process.stdin.write(json.dumps({"text": text, "language": self.language}) + "\n")
            process.stdin.close()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"LanguageTool {stage} exceeded {self._timeout_for(stage)} seconds")
                try:
                    line = events.get(timeout=min(remaining, 0.2))
                except queue.Empty:
                    if process.poll() is not None:
                        raise RuntimeError(f"LanguageTool worker exited unexpectedly (exit_code={process.returncode})")
                    try:
                        children = psutil.Process(process.pid).children(recursive=True)
                        java_processes = []
                        for child in children:
                            try:
                                name = child.name().lower()
                                if "java" in name:
                                    java_processes.append({
                                        "pid": child.pid, "name": name,
                                        "status": child.status(), "ppid": child.ppid(),
                                    })
                            except psutil.Error:
                                continue
                        new_java = [item for item in java_processes if item["pid"] not in observed_java_pids]
                        if new_java:
                            observed_java_pids.update(item["pid"] for item in new_java)
                            logger.info("LanguageTool Java process observed during startup (worker_pid=%s, java_processes=%s)",
                                        process.pid, new_java)
                    except psutil.Error:
                        pass
                    continue
                if line is None:
                    if process.poll() is not None:
                        raise RuntimeError(f"LanguageTool worker exited unexpectedly (exit_code={process.returncode})")
                    continue
                event = json.loads(line)
                event_type = event.get("event")
                if event_type in {
                    "worker_started", "python_imports_completed", "cache_path_resolved",
                    "cached_install_verified", "java_executable_located",
                    "language_tool_constructor_started", "language_tool_constructor_completed",
                    "java_processes_collected", "check_started", "check_completed",
                }:
                    # Log only startup metadata. In particular, never log the
                    # check result, which may contain user supplied text.
                    safe_fields = (
                        "elapsed_ms", "duration_ms", "java_tool_options_present",
                        "jar_exists", "language_resources_exist", "java_found", "java_version", "java_processes",
                    )
                    details = {key: event[key] for key in safe_fields if key in event}
                    if event_type == "java_executable_located" and details.get("java_found") is False:
                        logger.warning("LanguageTool initialization: Java missing from PATH")
                    if event_type == "cached_install_verified" and details.get("jar_exists") is False:
                        logger.warning("LanguageTool server JAR missing; initialization may require download")
                    logger.info("LanguageTool worker stage (event=%s, worker_pid=%s, details=%s)",
                                event_type, process.pid, details)
                if event_type == "init_started":
                    logger.info("LanguageTool initialization started (worker_pid=%s)", process.pid)
                elif event_type == "init_completed":
                    java_processes = event.get("java_processes", [])
                    logger.info(
                        "LanguageTool initialization completed (duration_ms=%s, worker_pid=%s, java_processes=%s)",
                        event.get("duration_ms"), process.pid, java_processes,
                    )
                    java_pids = [item.get("pid") for item in java_processes if item.get("pid")]
                    process.grammar_java_pids = java_pids
                    stage = "check"
                    deadline = time.monotonic() + CHECK_TIMEOUT_SECONDS
                elif event_type == "check_started":
                    logger.info("LanguageTool grammar check started (java_pids=%s)", java_pids)
                elif event_type == "check_completed":
                    logger.info("LanguageTool grammar check completed (duration_ms=%s)", event.get("duration_ms"))
                    final_result = event.get("result")
                elif event_type == "worker_done":
                    status = event.get("java_exit_status", {})
                    logger.info("LanguageTool Java process exit status (status=%s)", status)
                    break
                elif event_type == "failed":
                    failed_java = event.get("java_processes", [])
                    if failed_java:
                        java_pids = [item.get("pid") for item in failed_java if item.get("pid")]
                        process.grammar_java_pids = java_pids
                    logger.error(
                        "LanguageTool %s failed (exception_type=%s, java_pids=%s, observed_java_processes=%s, java_exit_status=%s)",
                        event.get("stage"), event.get("exception_type"), java_pids, sorted(observed_java_pids),
                        event.get("java_exit_status"),
                    )
                    try:
                        process.wait(timeout=TERMINATION_GRACE_SECONDS)
                        logger.error("LanguageTool worker exited after failure (worker_exit_code=%s)", process.returncode)
                    except subprocess.TimeoutExpired:
                        pass
                    self._terminate_worker(process)
                    return unavailable_result()

            process.wait(timeout=TERMINATION_GRACE_SECONDS)
            self._terminate_worker(process)  # Verify Java descendants were closed as well.
            if process.returncode != 0:
                logger.error("LanguageTool worker exited after result (exit_code=%s)", process.returncode)
                return unavailable_result()
            if not isinstance(final_result, dict):
                logger.error("LanguageTool worker returned no result")
                return unavailable_result()
            return final_result
        except (TimeoutError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            logger.error(
                "LanguageTool %s failed (worker_pid=%s, worker_exit_code=%s, java_pids=%s, observed_java_pids=%s, detail=%s)",
                stage, process.pid, process.poll(), java_pids, sorted(observed_java_pids), type(error).__name__,
            )
            self._terminate_worker(process)
            return unavailable_result()

    @staticmethod
    def _timeout_for(stage):
        return INITIALIZATION_TIMEOUT_SECONDS if stage == "initialization" else CHECK_TIMEOUT_SECONDS

    @staticmethod
    def _terminate_worker(process):
        """Kill the worker and its Java process group/tree, then verify cleanup."""
        pid = process.pid
        if os.name == "posix":
            import signal
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=TERMINATION_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
            remaining = []
            while time.monotonic() < deadline:
                remaining = []
                for item in psutil.process_iter(["pid", "status"]):
                    try:
                        if os.getpgid(item.info["pid"]) == pid and item.info["status"] != psutil.STATUS_ZOMBIE:
                            remaining.append(item.info["pid"])
                    except (ProcessLookupError, psutil.NoSuchProcess, PermissionError):
                        continue
                if not remaining:
                    logger.info("LanguageTool worker process group cleaned (pgid=%s, worker_exit_code=%s)", pid, process.returncode)
                    return
                time.sleep(0.05)
            if remaining:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=TERMINATION_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    logger.error("LanguageTool worker did not exit after SIGKILL (pgid=%s)", pid)
                verify_deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
                while time.monotonic() < verify_deadline:
                    remaining = []
                    for item in psutil.process_iter(["pid", "status"]):
                        try:
                            if os.getpgid(item.info["pid"]) == pid and item.info["status"] != psutil.STATUS_ZOMBIE:
                                remaining.append(item.info["pid"])
                        except (ProcessLookupError, psutil.NoSuchProcess, PermissionError):
                            continue
                    if not remaining:
                        logger.info("LanguageTool process group cleaned after SIGKILL (pgid=%s, worker_exit_code=%s)", pid, process.returncode)
                        return
                    time.sleep(0.05)
                logger.error("LanguageTool process group still has live members after SIGKILL (pgid=%s, pids=%s)", pid, remaining)
            return

        # Windows development fallback: terminate descendants before the worker.
        try:
            root = psutil.Process(pid)
            descendants = root.children(recursive=True)
        except psutil.NoSuchProcess:
            descendants = []
        for child_pid in getattr(process, "grammar_java_pids", []):
            try:
                candidate = psutil.Process(child_pid)
                if "java" not in candidate.name().lower():
                    continue
                if candidate not in descendants:
                    descendants.append(candidate)
            except psutil.NoSuchProcess:
                continue
        for child in descendants:
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        if process.poll() is None:
            try:
                process.terminate()
            except (OSError, psutil.Error):
                pass
        processes = list(descendants)
        if psutil.pid_exists(pid):
            processes.append(psutil.Process(pid))
        _, alive = psutil.wait_procs(processes, timeout=TERMINATION_GRACE_SECONDS)
        for item in alive:
            try:
                item.kill()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=TERMINATION_GRACE_SECONDS)
        if alive:
            logger.error("LanguageTool worker process tree still has live members (pid=%s, pids=%s)",
                         pid, [item.pid for item in alive])
        else:
            logger.info("LanguageTool worker process tree cleanup verified (pid=%s, worker_exit_code=%s)",
                        pid, process.poll())

    @staticmethod
    def _likely_name_or_technical_term(text, offset, excerpt):
        token = excerpt.strip(".,:;!?()[]{}\"'“”‘’")
        if not token:
            return False
        if token.lower() in TECHNICAL_TERMS:
            return True
        if any(character.isdigit() for character in token) or token.isupper() or (
            "-" in token and any(character.isupper() for character in token)
        ):
            return True
        prefix = text[:offset].rstrip()
        begins_sentence = not prefix or prefix[-1] in ".!?\n"
        return bool(not begins_sentence and token[:1].isupper() and token[1:].islower())

    def close(self):
        """LanguageTool workers are closed after each isolated analysis."""

    @classmethod
    def shutdown(cls):
        """No persistent LanguageTool process is kept by this analyzer."""
