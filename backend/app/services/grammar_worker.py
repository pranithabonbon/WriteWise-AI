"""Single-request LanguageTool worker used by GrammarAnalyzer."""

import json
import logging
import os
import sys
import time
import traceback
from pathlib import Path

import psutil

logger = logging.getLogger("writewise.grammar_worker")
_event_stream = sys.stdout


def _event(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=False), file=_event_stream, flush=True)


def _java_processes():
    found = []
    try:
        current = psutil.Process()
        for child in current.children(recursive=True):
            try:
                name = child.name().lower()
                if "java" in name:
                    found.append({"pid": child.pid, "name": name, "status": child.status()})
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
    try:
        request = json.loads(sys.stdin.readline())
        text = request["text"]
        language = request["language"]

        from app.services.grammar_analyzer import GrammarAnalyzer
        import language_tool_python

        _configure_language_tool_cache()
        # The wrapper may print startup diagnostics to stdout in debug mode;
        # reserve the worker's original stdout exclusively for JSON events.
        sys.stdout = sys.stderr
        started = time.monotonic()
        _event("init_started", timestamp=time.time())
        tool = language_tool_python.LanguageTool(language)
        java = _java_processes()
        _event("init_completed", timestamp=time.time(), duration_ms=round((time.monotonic() - started) * 1000), java_processes=java)

        stage = "check"
        _event("check_started", timestamp=time.time(), java_processes=_java_processes())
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
        _event("check_completed", timestamp=time.time(), duration_ms=round((time.monotonic() - started) * 1000), result=result, java_processes=_java_processes())
    except BaseException as error:
        _event(
            "failed", stage=stage, timestamp=time.time(), exception_type=type(error).__name__,
            detail=str(error), traceback=traceback.format_exc(), java_processes=_java_processes(),
            java_exit_status=_java_exit_status(tool),
        )
        raise
    finally:
        if tool is not None:
            try:
                tool.close()
            except Exception:
                logger.exception("LanguageTool close failed (java_processes=%s)", _java_processes())
        _event("worker_done", timestamp=time.time(), java_processes=_java_processes(),
               java_exit_status=_java_exit_status(tool))


if __name__ == "__main__":
    main()
