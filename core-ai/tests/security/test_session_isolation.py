"""Students behind one campus IP must never see each other's chat context."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from core_ai.data import memory_store
from core_ai.dependencies import register_component

HEADERS = {"Authorization": "Bearer test-secret-token-123"}
SHARED_IP = "14.160.1.1"
STUDENT_A = "11111111-1111-4111-8111-111111111111"
STUDENT_B = "22222222-2222-4222-8222-222222222222"
QUESTION = "Sinh viên đại học chính quy cần tích lũy tối thiểu bao nhiêu tín chỉ để tốt nghiệp?"


class RecordingLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def get_active_model_config(self):
        return SimpleNamespace(model="gpt-4o-mini", provider="openrouter")

    async def generate_stream(self, request):
        self.prompts.append("\n".join(message.content for message in request.messages))
        # No figures: the grounding guardrail rejects numbers missing from the mocked sources.
        yield "Sinh viên cần hoàn thành đủ số tín chỉ tích lũy theo chương trình đào tạo [src_1]."


@pytest.fixture
def llm(client: TestClient, monkeypatch) -> RecordingLLM:
    monkeypatch.setattr(memory_store, "_memory_store_instance", memory_store.SessionMemoryStore())
    recorder = RecordingLLM()
    register_component("llm_port", recorder)
    return recorder


@pytest.fixture
def cache(client: TestClient) -> AsyncMock:
    mock = AsyncMock()
    mock.get.return_value = None
    mock.get_semantic.return_value = None
    register_component("semantic_cache", mock)
    return mock


def ask(client: TestClient, message: str, conversation_id: str | None) -> None:
    response = client.post(
        "/v1/chat",
        json={
            "tenant_id": "vnua",
            "conversation_id": conversation_id,
            "client_ip": SHARED_IP,
            "message": message,
        },
        headers=HEADERS,
    )
    assert response.status_code == 200
    assert "event: answer.completed" in response.text


INTRO = f"Mình là Trần Văn Bình, sinh viên K68. {QUESTION}"


def test_same_ip_different_conversations_do_not_share_context(client, llm, cache) -> None:
    ask(client, INTRO, STUDENT_A)
    ask(client, QUESTION, STUDENT_B)

    assert len(llm.prompts) == 2
    assert "Trần Văn Bình" not in llm.prompts[1]
    assert "K68" not in llm.prompts[1]


def test_requests_without_conversation_id_have_no_memory(client, llm, cache) -> None:
    ask(client, INTRO, None)
    ask(client, QUESTION, None)

    assert "Trần Văn Bình" not in llm.prompts[1]


def test_same_conversation_still_remembers_the_student(client, llm, cache) -> None:
    ask(client, INTRO, STUDENT_A)
    ask(client, QUESTION, STUDENT_A)

    assert "Trần Văn Bình" in llm.prompts[1]


def test_only_context_free_answers_enter_the_shared_cache(client, llm, cache) -> None:
    ask(client, QUESTION, STUDENT_A)
    assert cache.set.await_count == 1

    # Second turn uses the student's history, so it must not be served to others.
    ask(client, QUESTION, STUDENT_A)
    assert cache.set.await_count == 1
