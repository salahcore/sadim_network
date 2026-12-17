import socket
import json
import os
import sys
from datetime import date
from datetime import datetime
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_WORKER", "false")

from app import app
from app.models import ai_service
from app.models.ai_providers.base import ChatAttachment, ChatRequest, ChatResponse
from app.models.ai_providers.gemini import GeminiProvider, GeminiTransientError


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def login(client, user_id=1, role="user"):
    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["role"] = role


def test_ai_allows_guest_page(client):
    response = client.get("/ai/")
    assert response.status_code == 200
    assert b"Sadeem AI" in response.data or "Sadeem AI".encode() in response.data


def test_guest_chat_not_persisted_to_db():
    with patch("app.models.ai_service._run_model", return_value={"content": "رد تجريبي", "tools": [], "provider": "gemini", "model": "x", "input_tokens": 1, "output_tokens": 1}):
        result = ai_service.guest_chat([], "ما هي شبكة سديم؟")
    assert result["content"] == "رد تجريبي"
    assert result.get("persisted") is False


def test_private_conversation_isolated(client):
    login(client, user_id=10)
    with patch("app.routes.ai._conversation", return_value=None):
        response = client.get("/ai/conversations/999")
    assert response.status_code == 404


def test_link_validation_removes_unknown_ids():
    with patch("app.models.ai_service._rows", side_effect=[[], []]):
        result = ai_service._validate_links("[كتاب غير موجود](/library/999)")
    assert result == "كتاب غير موجود"


def test_tool_results_are_json_serializable():
    value = {"price": ai_service._json(__import__("decimal").Decimal("12.50"))}
    assert json.dumps(value) == '{"price": 12.5}'


def test_ai_failure_message_survives_local_fallback_failure(monkeypatch):
    def fail_fallback(message):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ai_service, "_database_fallback", fail_fallback)

    assert "تعذّر إكمال الإجابة من Sadeem AI" in ai_service._unavailable_response("سؤال")


def test_chat_rejects_missing_or_unowned_conversation_before_inserting(monkeypatch):
    class Cursor:
        def __init__(self):
            self.queries = []

        def execute(self, query, params=()):
            self.queries.append((query, params))

        def fetchone(self):
            return None

    class Connection:
        def __init__(self):
            self.cursor_instance = Cursor()

        def cursor(self):
            return self.cursor_instance

        def close(self):
            pass

    connection = Connection()
    monkeypatch.setattr(ai_service.AIQuota, "check_quota", lambda *args: (True, None))
    monkeypatch.setattr(ai_service, "get_db_connection", lambda: connection)

    with pytest.raises(ValueError, match="conversation_not_found"):
        ai_service.chat(12, 99, "test")

    assert connection.cursor_instance.queries[-1][1] == (99, 12)
    assert not any(
        query.lstrip().startswith("INSERT INTO ai_messages")
        for query, _ in connection.cursor_instance.queries
    )


def test_chat_returns_fallback_when_conversation_disappears(monkeypatch, caplog):
    class Cursor:
        def __init__(self, conversation_exists):
            self.conversation_exists = conversation_exists
            self.state = ""
            self.queries = []

        def execute(self, query, params=()):
            self.queries.append((query, params))
            if query.startswith("SELECT id FROM ai_conversations"):
                self.state = "conversation"
            elif query.startswith("SELECT role, content FROM ai_messages"):
                self.state = "history"
            elif query.startswith("INSERT INTO ai_messages"):
                self.state = "user_message"
            elif query.startswith("INSERT INTO ai_usage"):
                self.state = "usage"

        def fetchone(self):
            if self.state == "conversation":
                return (99,) if self.conversation_exists else None
            if self.state == "user_message":
                return (501,)
            if self.state == "usage":
                return (601,)
            raise AssertionError(f"Unexpected fetchone state: {self.state}")

        def fetchall(self):
            assert self.state == "history"
            return []

    class Connection:
        def __init__(self, conversation_exists):
            self.cursor_instance = Cursor(conversation_exists)
            self.committed = False
            self.rolled_back = False

        def cursor(self):
            return self.cursor_instance

        def commit(self):
            self.committed = True

        def rollback(self):
            self.rolled_back = True

        def close(self):
            pass

    initial_connection = Connection(conversation_exists=True)
    fallback_connection = Connection(conversation_exists=False)
    connections = [initial_connection, fallback_connection]
    monkeypatch.setattr(ai_service.AIQuota, "check_quota", lambda *args: (True, None))
    monkeypatch.setattr(ai_service, "get_db_connection", lambda: connections.pop(0))
    monkeypatch.setattr(ai_service, "_extract_explicit_knowledge", lambda *args: None)

    def fail_model(*args, **kwargs):
        raise RuntimeError("Gemini HTTP 503")

    monkeypatch.setattr(ai_service, "_run_model", fail_model)
    monkeypatch.setattr(ai_service, "_database_fallback", lambda message: "Local fallback")

    usage_calls = []

    def fail_usage_recording(user_id, event_type, **kwargs):
        usage_calls.append(kwargs)
        raise RuntimeError("usage database unavailable")

    monkeypatch.setattr(ai_service.AIQuota, "record_usage", fail_usage_recording)

    result = ai_service.chat(12, 99, "normal question")

    assert "تعذّر إكمال الإجابة من Sadeem AI" in result["content"]
    assert "Local fallback" in result["content"]
    assert fallback_connection.rolled_back
    assert not any(
        query.lstrip().startswith("INSERT INTO ai_messages")
        for query, _ in fallback_connection.cursor_instance.queries
    )
    assert usage_calls == [{"model": "database-fallback", "conversation_id": None}]
    assert "AI fallback was not persisted" in caplog.text
    assert "AI fallback usage recording failed" in caplog.text


def test_gemini_request_uses_rest_tool_schema(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    provider = GeminiProvider()
    payloads = []

    def fake_http_json(url, payload, headers, timeout):
        payloads.append(payload)
        return {
            "candidates": [{
                "content": {"parts": [{"text": "تم"}]},
                "finishReason": "STOP",
            }]
        }

    monkeypatch.setattr("app.models.ai_providers.gemini._http_json", fake_http_json)
    provider.generate(ChatRequest(
        system_prompt="تعليمات",
        messages=[{"role": "user", "content": "اختبر"}],
        tools=[{"function_declarations": [{"name": "find", "parameters": {"type": "OBJECT"}}]}],
    ))

    assert payloads[0]["systemInstruction"]["parts"][0]["text"] == "تعليمات"
    assert payloads[0]["tools"] == [{
        "functionDeclarations": [{"name": "find", "parameters": {"type": "OBJECT"}}],
    }]


@pytest.mark.parametrize(
    ("failure", "message"),
    [("503", "HTTP 503"), ("timeout", "timed out")],
)
def test_gemini_503_and_timeout_use_fallback_without_key_retries(
    monkeypatch,
    caplog,
    failure,
    message,
):
    monkeypatch.setenv("GEMINI_MODEL", "primary-model")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "fallback-model")
    provider = GeminiProvider()
    provider._keys = lambda: ["first-key", "second-key"]
    requests = []

    def fail_request(request, timeout):
        requests.append(request.full_url)
        if failure == "503":
            raise HTTPError(
                request.full_url,
                503,
                "Service Unavailable",
                None,
                BytesIO(b"temporary overload"),
            )
        raise socket.timeout("request timed out")

    monkeypatch.setattr("urllib.request.urlopen", fail_request)

    with pytest.raises(RuntimeError, match=message):
        provider.generate(ChatRequest(
            system_prompt="test",
            messages=[{"role": "user", "content": "test"}],
        ))

    assert len(requests) == 2
    assert "/models/primary-model:" in requests[0]
    assert "/models/fallback-model:" in requests[1]
    assert requests[0].rsplit("?key=", 1)[1] == requests[1].rsplit("?key=", 1)[1]
    assert message in caplog.text


def test_gemini_returns_response_from_fallback_model(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "primary-model")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "fallback-model")
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    provider = GeminiProvider()
    requests = []

    def fake_http_json(url, payload, headers, timeout):
        requests.append(url)
        if "/models/primary-model:" in url:
            raise GeminiTransientError("Gemini HTTP 503")
        return {
            "candidates": [{
                "content": {"parts": [{"text": "رد احتياطي"}]},
                "finishReason": "STOP",
            }]
        }

    monkeypatch.setattr("app.models.ai_providers.gemini._http_json", fake_http_json)
    response = provider.generate(ChatRequest(
        system_prompt="تعليمات",
        messages=[{"role": "user", "content": "اختبر"}],
    ))

    assert response.text == "رد احتياطي"
    assert response.model == "fallback-model"
    assert len(requests) == 2


def test_gemini_max_tokens_is_not_returned_as_complete(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    monkeypatch.setattr(
        "app.models.ai_providers.gemini._http_json",
        lambda *args, **kwargs: {
            "candidates": [{
                "content": {"parts": [{"text": "إجابة مبتورة"}]},
                "finishReason": "MAX_TOKENS",
            }]
        },
    )

    with pytest.raises(RuntimeError, match="MAX_TOKENS"):
        GeminiProvider().generate(ChatRequest(
            system_prompt="تعليمات",
            messages=[{"role": "user", "content": "اختبر"}],
        ))


def test_gemini_extracts_function_arguments_and_keeps_signature(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    parts = [{
        "functionCall": {
            "id": "call-1",
            "name": "get_book",
            "args": '{"book_id": 12}',
        },
        "thoughtSignature": "signature-data",
    }]
    monkeypatch.setattr(
        "app.models.ai_providers.gemini._http_json",
        lambda *args, **kwargs: {
            "candidates": [{
                "content": {"parts": parts},
                "finishReason": "STOP",
            }]
        },
    )

    response = GeminiProvider().generate(ChatRequest(
        system_prompt="تعليمات",
        messages=[{"role": "user", "content": "كتاب"}],
    ))

    assert response.tool_calls == [{
        "id": "call-1",
        "name": "get_book",
        "args": {"book_id": 12},
    }]
    assert response.raw["candidates"][0]["content"]["parts"] == parts


@pytest.mark.parametrize("finish_reason", ["SAFETY", "RECITATION", "OTHER"])
def test_gemini_rejects_non_stop_finish_reasons(monkeypatch, finish_reason):
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    monkeypatch.setattr(
        "app.models.ai_providers.gemini._http_json",
        lambda *args, **kwargs: {
            "candidates": [{
                "content": {"parts": [{"text": "غير مكتمل"}]},
                "finishReason": finish_reason,
            }]
        },
    )

    with pytest.raises(RuntimeError, match=finish_reason):
        GeminiProvider().generate(ChatRequest(
            system_prompt="تعليمات",
            messages=[{"role": "user", "content": "اختبر"}],
        ))


def test_gemini_missing_candidates_is_explicit(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_1", "test-key")
    monkeypatch.setattr(
        "app.models.ai_providers.gemini._http_json",
        lambda *args, **kwargs: {"candidates": []},
    )

    with pytest.raises(RuntimeError, match="no candidates"):
        GeminiProvider().generate(ChatRequest(
            system_prompt="تعليمات",
            messages=[{"role": "user", "content": "اختبر"}],
        ))


def test_gemini_parallel_and_sequential_function_calls_keep_native_parts(monkeypatch):
    def response(parts, text="", input_tokens=0, output_tokens=0):
        calls = [
            part["functionCall"]
            for part in parts
            if "functionCall" in part
        ]
        return ChatResponse(
            text=text,
            model="gemini-3.8-flash",
            provider="gemini",
            raw={"candidates": [{
                "content": {"parts": parts},
                "finishReason": "STOP",
            }]},
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            tool_calls=calls,
        )

    first_parts = [
        {"functionCall": {"name": "search_library", "args": {"query": "كتاب"}}},
        {
            "functionCall": {"name": "unknown_tool", "args": {}},
            "thoughtSignature": "preserve-this-signature",
        },
    ]
    initial = response(first_parts, input_tokens=2, output_tokens=1)
    next_round = response([
        {"functionCall": {"name": "search_articles", "args": {"query": "مقال"}}},
    ], input_tokens=3, output_tokens=2)
    final = response(
        [{"text": "تم العثور على نتائج"}],
        text="تم العثور على نتائج",
        input_tokens=4,
        output_tokens=3,
    )
    followups = []
    handler_calls = []

    monkeypatch.setattr(
        ai_service.ProviderRouter,
        "generate",
        lambda self, request, prefer_vision=False: initial,
    )

    def generate_followup(self, request):
        followups.append(request)
        return (next_round, final)[len(followups) - 1]

    monkeypatch.setattr(GeminiProvider, "generate", generate_followup)
    monkeypatch.setitem(
        ai_service.TOOL_HANDLERS,
        "search_library",
        lambda **kwargs: handler_calls.append(("library", kwargs)) or [{"id": 7}],
    )
    monkeypatch.setitem(
        ai_service.TOOL_HANDLERS,
        "search_articles",
        lambda **kwargs: handler_calls.append(("articles", kwargs)) or [{"id": 8}],
    )
    monkeypatch.setattr(ai_service, "_ground_links", lambda text: text)
    monkeypatch.setattr(ai_service, "_validate_links", lambda text: text)

    result = ai_service._run_model(
        [{"role": "user", "content": "ابحث"}],
        attachments=[ChatAttachment("test.png", "image/png", b"image-data")],
    )

    assert followups[0].messages[0]["parts"][1]["inline_data"]["mime_type"] == "image/png"
    first_followup_parts = followups[0].messages[-2]["parts"]
    first_tool_results = followups[0].messages[-1]["parts"]
    assert first_followup_parts == first_parts
    assert first_followup_parts[1]["thoughtSignature"] == "preserve-this-signature"
    assert [part["functionResponse"]["name"] for part in first_tool_results] == [
        "search_library",
        "unknown_tool",
    ]
    assert first_tool_results[1]["functionResponse"]["response"]["result"] == {
        "error": "unknown_function",
    }
    assert handler_calls == [
        ("library", {"query": "كتاب"}),
        ("articles", {"query": "مقال"}),
    ]
    assert len(followups) == 2
    assert result["tools"] == ["search_library", "unknown_tool", "search_articles"]
    assert (result["input_tokens"], result["output_tokens"]) == (9, 6)


def test_gemini_function_call_rounds_are_bounded(monkeypatch):
    call = {"name": "unknown_tool", "args": {}}
    repeated = ChatResponse(
        text="",
        model="gemini-3.8-flash",
        provider="gemini",
        raw={"candidates": [{
            "content": {"parts": [{"functionCall": call}]},
            "finishReason": "STOP",
        }]},
        tool_calls=[call],
    )
    monkeypatch.setattr(
        ai_service.ProviderRouter,
        "generate",
        lambda self, request, prefer_vision=False: repeated,
    )
    followup_count = []
    monkeypatch.setattr(
        GeminiProvider,
        "generate",
        lambda self, request: followup_count.append(request) or repeated,
    )

    with pytest.raises(RuntimeError, match="exceeded 5 function-call rounds"):
        ai_service._run_model([{"role": "user", "content": "استمر"}])
    assert len(followup_count) == ai_service.MAX_FUNCTION_CALL_ROUNDS


def test_admin_conversation_filters_include_user_and_date():
    from app.routes.admin.ai import _conversation_filters

    with app.test_request_context(
        "/dashboard/ai-conversations?q=مساعدة&user_id=12"
        "&date_from=2026-12-01&date_to=2026-12-09&status=success"
    ):
        filters, where_sql, params = _conversation_filters()

    assert filters["user_id"] == "12"
    assert "plainto_tsquery('simple', %s)" in where_sql
    assert "c.user_id = %s" in where_sql
    assert params[4:] == [
        "success",
        12,
        date(2026, 12, 1),
        date(2026, 12, 10),
    ]


def test_admin_conversation_csv_escapes_spreadsheet_formulas():
    from app.routes.admin.ai import _csv_safe

    assert _csv_safe("=1+1") == "'=1+1"
    assert _csv_safe(" normal text") == " normal text"


def test_admin_conversation_list_paginates_and_exports_messages(client, monkeypatch):
    from app.routes.admin import ai as admin_ai

    created_at = datetime(2026, 12, 9, 9, 0)
    conversation_row = (
        71, "محادثة اختبار", created_at, created_at, 9, "samer", "Samer",
        "success", 2, None, created_at,
    )
    csv_row = (
        71, "samer", "Samer", "محادثة اختبار", created_at, created_at,
        "success", 2, "user", created_at, "=1+1",
    )
    query_log = []

    class FakeCursor:
        def __init__(self):
            self.kind = ""
            self.exported = False

        def execute(self, query, params=()):
            normalized = " ".join(query.split())
            query_log.append((normalized, params))
            if normalized.startswith("SELECT COUNT(*) FILTER"):
                self.kind = "stats"
            elif normalized.startswith("SELECT COUNT(*)"):
                self.kind = "count"
            elif normalized.startswith("SELECT c.id, c.title"):
                self.kind = "conversations"
                self.params = params
            elif normalized.startswith("SELECT c.id,"):
                self.kind = "csv"
            elif normalized.startswith("INSERT INTO audit_logs"):
                self.kind = "audit"
            else:
                raise AssertionError(f"Unexpected query: {normalized}")

        def fetchone(self):
            if self.kind == "count":
                return (51,)
            if self.kind == "stats":
                return (1, 5, 4, 1)
            raise AssertionError(f"Unexpected fetchone for {self.kind}")

        def fetchall(self):
            assert self.kind == "conversations"
            return [conversation_row]

        def fetchmany(self, size):
            assert self.kind == "csv"
            if self.exported:
                return []
            self.exported = True
            return [csv_row]

        def close(self):
            pass

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(admin_ai, "get_db_connection", FakeConnection)
    login(client, user_id=1, role="admin")

    page_response = client.get("/dashboard/ai-conversations?page=2")
    assert page_response.status_code == 200
    assert "عرض جميع المحادثات" in page_response.get_data(as_text=True)
    assert "الصفحة 2 من 2" in page_response.get_data(as_text=True)
    conversation_query = next(
        params for query, params in query_log
        if query.startswith("SELECT c.id, c.title")
    )
    assert conversation_query[-2:] == (50, 50)

    csv_response = client.get("/dashboard/ai-conversations/export.csv")
    csv_text = csv_response.get_data(as_text=True)
    assert csv_response.status_code == 200
    assert csv_response.mimetype == "text/csv"
    assert "معرف المحادثة" in csv_text
    assert "'=1+1" in csv_text
