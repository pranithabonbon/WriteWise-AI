import json
from unittest.mock import MagicMock

import pytest
from flask import Flask
from google.genai import types

from app.services.grammar_analyzer import GrammarAnalyzer, unavailable_result


@pytest.fixture
def provider(monkeypatch):
    app = Flask(__name__)
    app.config.update(GRAMMAR_ENGINE="gemini", LLM_PROVIDER="gemini",
                      GEMINI_API_KEY="private-key", LLM_MODEL="test")
    client = MagicMock()
    monkeypatch.setattr("app.services.gemini_grammar.genai.Client", client)
    generate = client.return_value.__enter__.return_value.models.generate_content
    with app.app_context():
        yield generate


def response(*items, reason="STOP"):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        finish_reason=reason, content=types.Content(parts=[
            types.Part(text=json.dumps({"findings": items}))
        ])
    )])


def issue(kind, phrase, occurrence=1):
    return dict(kind=kind, matched_text=phrase, occurrence=occurrence,
                suggestions=["goes"], message="Review this phrase.")


def test_spans_and_counts(provider):
    provider.return_value = response(
        issue("grammar", "go", 2), issue("grammar", "go", 2),
        issue("misspelling", "teh"), issue("style", "very"),
        issue("misspelling", "MongoDB"))
    result = GrammarAnalyzer().analyze("\U0001f600 go She go teh very MongoDB")
    assert result["available"]
    assert result["error_count"] == result["possible_error_count"] == 1
    assert result["style_suggestion_count"] == result["ignored_name_or_term_count"] == 1
    first = result["errors"][0]
    assert (first["offset"], first["length"], first["suggestions"]) == (10, 2, ["goes"])
    provider.assert_called_once()


def test_empty_success(provider):
    provider.return_value = response()
    assert GrammarAnalyzer().analyze("We agree.")["error_count"] == 0


@pytest.mark.parametrize("bad", [
    response(issue("grammar", "invented")), response(reason="MAX_TOKENS"),
    response({"unexpected": "private-text"}), TimeoutError("private-key private-text"),
])
def test_failure_is_private_and_unavailable(provider, bad, caplog):
    provider.side_effect = [bad]
    assert GrammarAnalyzer().analyze("private-text") == unavailable_result()
    assert "Gemini grammar failed" in caplog.text
    assert "private" not in caplog.text


def test_analysis_route_with_real_sdk_and_mock_transport(monkeypatch):
    from google.genai import _api_client
    from app.routes.analyze import analyze_bp

    def send(self, http_method, path, request_dict, http_options=None):
        assert "generateContent" in path
        assert request_dict["generationConfig"]["responseMimeType"] == "application/json"
        return _api_client.SdkHttpResponse(headers={}, body=response(
            issue("grammar", "go")
        ).model_dump_json(by_alias=True, exclude_none=True))

    monkeypatch.setattr(_api_client.BaseApiClient, "request", send)
    app = Flask(__name__)
    app.config.update(GRAMMAR_ENGINE="gemini", LLM_PROVIDER="gemini",
                      GEMINI_API_KEY="fake", LLM_MODEL="gemini-test")
    app.register_blueprint(analyze_bp, url_prefix="/api")
    result = app.test_client().post("/api/analyze", json={"text": "She go to school every day."})
    assert result.status_code == 200
    assert result.json["grammar"]["error_count"] == 1
    assert {"score", "readability", "vocabulary", "sentence_complexity"} <= result.json.keys()
