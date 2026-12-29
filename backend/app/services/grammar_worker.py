"""Single-request LanguageTool worker used by GrammarAnalyzer."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import psutil

_event_stream = sys.stdout
_worker_started = time.monotonic()


def _event(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=False), file=_event_stream, flush=True)


def _stage(event, **details):
    _event(event, elapsed_ms=round((time.monotonic() - _worker_started) * 1000), **details)


def _java_processes():
    found = []
    try:
        current = psutil.Process()
        for child in current.children(recursive=True):
            try:
                name = child.name().lower()
                if "java" in name:
                    found.append({"pid": child.pid, "ppid": child.ppid(), "name": name, "status": child.status()})
            except psutil.Error:
                continue
    except psutil.Error:
        pass
    return found


def _java_exit_status(tool):
    """Read exit status opportunistically; never use this private handle for control."""
    server_process = getattr(tool, "_server", None) if tool is not None else None
    poll = getattr(server_process, "poll", None)
    if not callable(poll):
        return {"available": False, "reason": "wrapper exposes no process status"}
    try:
        return {"available": True, "pid": server_process.pid, "exit_code": poll()}
    except Exception as error:
        return {"available": False, "reason": type(error).__name__}


def _configure_language_tool_cache():
    cache_root = Path(os.environ.get("LTP_PATH", Path.home() / ".cache" / "language_tool_python")).expanduser()
    configured = os.environ.get("WRITEWISE_LANGUAGETOOL_JAR_DIR")
    preferred = Path(configured or cache_root / "LanguageTool-6.9-SNAPSHOT").expanduser()
    if configured:
        install = preferred
    elif preferred.is_dir():
        install = preferred
    else:
        install = next(iter(sorted(
            (path for path in cache_root.glob("LanguageTool-*") if path.is_dir()),
            reverse=True,
        )), None)
    os.environ.setdefault("LTP_PATH", str(cache_root))
    if install is not None:
        os.environ.setdefault("LTP_JAR_DIR_PATH", str(install))
    effective_install = Path(os.environ["LTP_JAR_DIR_PATH"]).expanduser() if os.environ.get("LTP_JAR_DIR_PATH") else install
    return cache_root, effective_install


def _verify_install(install):
    jar = install / "languagetool-server.jar" if install else None
    jar_exists = bool(jar and jar.is_file())
    resources_exist = False
    if install and install.is_dir():
        resources_exist = (install / "org" / "languagetool" / "resource").is_dir()
        if not resources_exist:
            for candidate in install.glob("*.jar"):
                try:
                    with zipfile.ZipFile(candidate) as archive:
                        if any(name.startswith("org/languagetool/resource/") for name in archive.namelist()):
                            resources_exist = True
                            break
                except (OSError, zipfile.BadZipFile):
                    continue
    return jar, jar_exists, resources_exist


def _java_version(java_path):
    if not java_path:
        return None
    try:
        result = subprocess.run([java_path, "-version"], capture_output=True, text=True, timeout=3, check=False)
        version = re.search(r'version "(\d+[.\d]*)', result.stderr or result.stdout)
        return version.group(1) if version else None
    except (OSError, subprocess.TimeoutExpired) as error:
        return type(error).__name__


def _serialize_match(match, text, analyzer):
    issue_type = str(getattr(match, "ruleIssueType", "") or "").lower()
    raw_category = getattr(match, "category", "")
    category = getattr(raw_category, "name", raw_category)
    if issue_type == "style" or str(category).lower() == "style":
        classification = "style_suggestion"
    elif issue_type == "grammar":
        classification = "grammar_error"
    else:
        classification = "possible_error"
    offset = int(getattr(match, "offset", 0) or 0)
    length = int(getattr(match, "errorLength", 0) or 0)
    excerpt = text[offset:offset + length]
    if issue_type in ("misspelling", "typographical") and analyzer._likely_name_or_technical_term(text, offset, excerpt):
        return None
    return {
        "message": match.message,
        "rule_id": match.ruleId,
        "category": str(category),
        "error_type": issue_type,
        "classification": classification,
        "confidence": "review" if classification == "possible_error" else "rule-based",
        "offset": offset,
        "length": length,
        "context": match.context,
        "suggestions": match.replacements[:5],
        "matched_text": excerpt,
    }


def main():
    tool = None
    stage = "initialization"
    # Emit the first event before reading the request so parent-side timeout
    # reports can distinguish a worker that never reached Python startup.
    sys.stdout = sys.stderr
    _stage("worker_started", java_tool_options_present=bool(os.environ.get("JAVA_TOOL_OPTIONS")))
    try:
        stage = "request"
        request = json.loads(sys.stdin.readline())
        text = request["text"]
        language = request["language"]

        stage = "Python imports"
        from app.services.grammar_analyzer import GrammarAnalyzer
        import language_tool_python
        _stage("python_imports_completed")

        stage = "LanguageTool cache resolution"
        cache_root, install = _configure_language_tool_cache()
        _stage("cache_path_resolved", cache_path=str(install or cache_root))
        jar, jar_exists, resources_exist = _verify_install(install)
        _stage("cached_install_verified", jar_path=str(jar) if jar else None,
               jar_exists=jar_exists, language_resources_exist=resources_exist)
        java_path = shutil.which("java")
        _stage("java_executable_located", java_found=bool(java_path), java_version=_java_version(java_path))
        # The wrapper may print startup diagnostics to stdout in debug mode;
        # reserve the worker's original stdout exclusively for JSON events.
        started = time.monotonic()
        _stage("init_started", timestamp=time.time())
        stage = "constructor"
        _stage("language_tool_constructor_started")
        tool = language_tool_python.LanguageTool(language)
        constructor_duration = round((time.monotonic() - started) * 1000)
        _stage("language_tool_constructor_completed", duration_ms=constructor_duration)
        java = _java_processes()
        _stage("java_processes_collected", java_processes=java)
        _event("init_completed", timestamp=time.time(), duration_ms=constructor_duration, java_processes=java)

        stage = "check"
        _stage("check_started", timestamp=time.time(), java_processes=_java_processes())
        started = time.monotonic()
        matches = tool.check(text)
        serialized = [item for match in matches if (item := _serialize_match(match, text, GrammarAnalyzer)) is not None]
        definite = sum(item["classification"] == "grammar_error" for item in serialized)
        possible = sum(item["classification"] == "possible_error" for item in serialized)
        style = sum(item["classification"] == "style_suggestion" for item in serialized)
        ignored = len(matches) - len(serialized)
        result = {
            "available": True,
            "error_count": definite,
            "possible_error_count": possible,
            "style_suggestion_count": style,
            "ignored_name_or_term_count": ignored,
            "errors": serialized,
            "message": f"Grammar check found {definite} likely grammar error(s), {possible} item(s) to review, and {style} style suggestion(s).",
        }
        _stage("check_completed", timestamp=time.time(), duration_ms=round((time.monotonic() - started) * 1000), result=result, java_processes=_java_processes())
    except BaseException as error:
        _event(
            "failed", stage=stage, timestamp=time.time(), exception_type=type(error).__name__,
            java_processes=_java_processes(),
            java_exit_status=_java_exit_status(tool),
        )
        raise SystemExit(1) from None
    finally:
        if tool is not None:
            try:
                tool.close()
            except Exception:
                _event("failed", stage="close", exception_type="CloseError")
        _stage("worker_done", timestamp=time.time(), java_processes=_java_processes(),
               java_exit_status=_java_exit_status(tool))


if __name__ == "__main__":
    main()
