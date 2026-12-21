import json

from typing import Any
from unittest.mock import MagicMock

import pytest

from schemas.open_ai_schemas import CategoryRequest
from services.open_ai_services import OpenAIService


class FakeCompletions:
    """Фейковый chat.completions для OpenAI-совместимого клиента."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        message = MagicMock()
        message.content = self.content
        choice = MagicMock()
        choice.message = message
        response = MagicMock()
        response.choices = [choice]
        return response


class FakeClient:
    """Фейковый OpenAI клиент."""

    def __init__(self, content: str) -> None:
        self.completions = FakeCompletions(content)
        chat = MagicMock()
        chat.completions = self.completions
        self.chat = chat


@pytest.mark.asyncio
async def test_open_ai_service_resolves_list_and_found_values() -> None:
    response = {
        "items": [
            {
                "id": 0,
                "group": "элит парфюм",
                "subgroup": "лицензия***",
                "group_suggestion": None,
                "subgroup_suggestion": None,
            },
            {
                "id": 1,
                "group": "",
                "subgroup": "",
                "group_suggestion": "Новая группа",
                "subgroup_suggestion": "Новая подгруппа",
            },
            {
                "id": 2,
                "group": "Элит Парфюм",
                "subgroup": "Придуманная подгруппа",
                "group_suggestion": None,
                "subgroup_suggestion": None,
            },
        ]
    }
    service = OpenAIService(
        api_key="test-key",
        mock_mode=False,
        batch_size=10,
        model="test-model",
    )
    fake_client = FakeClient(json.dumps(response, ensure_ascii=False))
    service._client = fake_client  # type: ignore[assignment]

    catalog = {
        "Элит Парфюм": ["Лицензия***", "Оригинал"],
        "Для дома": ["Свечи"],
    }
    requests = [
        CategoryRequest(id=0, name="Товар 0"),
        CategoryRequest(id=1, name="Товар 1"),
        CategoryRequest(id=2, name="Товар 2"),
    ]

    matches = await service.classify_products(requests, catalog)

    assert matches[0].group == "Элит Парфюм"
    assert matches[0].subgroup == "Лицензия***"
    assert matches[0].group_source == "list"
    assert matches[0].subgroup_source == "list"

    assert matches[1].group == "Новая группа"
    assert matches[1].subgroup == "Новая подгруппа"
    assert matches[1].group_source == "found"
    assert matches[1].subgroup_source == "found"

    assert matches[2].group == "Элит Парфюм"
    assert matches[2].group_source == "list"
    assert matches[2].subgroup == "Придуманная подгруппа"
    assert matches[2].subgroup_source == "found"

    assert len(fake_client.completions.calls) == 1
    call = fake_client.completions.calls[0]
    assert call["model"] == "test-model"
    assert call["response_format"] == {"type": "json_object"}
    user_prompt = call["messages"][1]["content"]
    assert "Элит Парфюм: Лицензия***; Оригинал" in user_prompt
    assert "Товар 0" in user_prompt

    matches_again = await service.classify_products(requests, catalog)
    assert len(fake_client.completions.calls) == 1
    assert matches_again == matches


@pytest.mark.asyncio
async def test_open_ai_service_mock_mode_returns_empty() -> None:
    service = OpenAIService(mock_mode=True)
    matches = await service.classify_products(
        [CategoryRequest(id=0, name="Товар")],
        {"Группа": ["Подгруппа"]},
    )
    assert len(matches) == 1
    assert matches[0].group == ""
    assert matches[0].subgroup == ""
    assert matches[0].group_source is None
