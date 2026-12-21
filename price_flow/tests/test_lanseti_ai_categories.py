import json

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from openpyxl import Workbook, load_workbook

from schemas.open_ai_schemas import CategoryMatch, CategoryRequest
from services.open_ai_services import OpenAIService
from services.prices.lanseti.price_loader import PriceLoader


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


class FakeOpenAIService:
    """Фейковый сервис классификации для PriceLoader."""

    def __init__(self, matches: list[CategoryMatch]) -> None:
        self.matches = matches
        self.requests: list[CategoryRequest] = []
        self.catalog: dict[str, list[str]] = {}

    async def classify_products(
        self,
        requests: list[CategoryRequest],
        catalog: dict[str, list[str]],
    ) -> list[CategoryMatch]:
        self.requests = requests
        self.catalog = catalog
        return self.matches


def _loader(open_ai_service: Any) -> PriceLoader:
    return PriceLoader(
        settings=MagicMock(),
        supplier_codes_repo=MagicMock(),
        file_uploader=MagicMock(),
        open_ai_service=open_ai_service,
    )


def test_build_valid_catalog_from_supplier_codes() -> None:
    loader = _loader(MagicMock())
    supplier_data = pd.DataFrame(
        {
            "code": [1, 2, 3, 4],
            "category": [
                "Элит Парфюм",
                "Элит Парфюм",
                "Для дома",
                None,
            ],
            "subcategory": [
                "Лицензия***",
                "Оригинал",
                "Свечи",
                None,
            ],
        }
    )

    catalog = loader._build_valid_catalog(supplier_data)

    assert catalog == {
        "Для дома": ["Свечи"],
        "Элит Парфюм": ["Лицензия***", "Оригинал"],
    }


@pytest.mark.asyncio
async def test_fill_missing_categories_with_ai() -> None:
    fake_service = FakeOpenAIService(
        [
            CategoryMatch(
                group="Элит Парфюм",
                subgroup="Лицензия***",
                group_source="list",
                subgroup_source="list",
            ),
            CategoryMatch(
                group="",
                subgroup="Найдено в интернете",
                group_source=None,
                subgroup_source="found",
            ),
            CategoryMatch(
                group="Для дома",
                subgroup="Свечи",
                group_source="list",
                subgroup_source="list",
            ),
        ]
    )
    loader = _loader(fake_service)
    df = pd.DataFrame(
        {
            "Код": [1, 2, 3, 4, 5, 6],
            "Наименование": [
                "Товар без группы",
                "Товар с нулевой ценой",
                "Товар с известной группой",
                "Товар заполнен",
                "Товар с отрицательной ценой",
                "Товар найденный",
            ],
            "Цена": [100.0, 0.0, 50.0, 70.0, -10.0, 30.0],
            "category": [
                None,
                None,
                "Элит Парфюм",
                "Готовая группа",
                None,
                None,
            ],
            "subcategory": [
                None,
                None,
                None,
                "Готовая подгруппа",
                None,
                None,
            ],
            "_not_fill_group": [True, True, True, False, True, True],
        }
    )
    supplier_data = pd.DataFrame(
        {
            "code": [1, 2, 3],
            "category": ["Элит Парфюм", "Элит Парфюм", "Для дома"],
            "subcategory": ["Лицензия***", "Оригинал", "Свечи"],
        }
    )
    details: dict[str, Any] = {}

    result = await loader._fill_missing_categories_with_ai(
        df, supplier_data, details
    )

    assert result.at[0, "category"] == "Элит Парфюм"
    assert result.at[0, "subcategory"] == "Лицензия***"
    assert result.at[0, "_group_ai_source"] == "list"
    assert result.at[0, "_subgroup_ai_source"] == "list"
    assert (
        result.at[0, "_not_fill_group"] is False
        or not result.at[0, "_not_fill_group"]
    )

    assert pd.isna(result.at[1, "category"])
    assert result.at[1, "_group_ai_source"] is None

    assert result.at[2, "category"] == "Элит Парфюм"
    assert result.at[2, "subcategory"] == "Найдено в интернете"
    assert result.at[2, "_group_ai_source"] is None
    assert result.at[2, "_subgroup_ai_source"] == "found"

    assert result.at[3, "category"] == "Готовая группа"
    assert result.at[3, "_group_ai_source"] is None

    assert pd.isna(result.at[4, "category"])
    assert result.at[5, "category"] == "Для дома"
    assert result.at[5, "subcategory"] == "Свечи"
    assert result.at[5, "_group_ai_source"] == "list"
    assert not bool(result.at[5, "_not_fill_group"])

    assert [request.name for request in fake_service.requests] == [
        "Товар без группы",
        "Товар с известной группой",
        "Товар найденный",
    ]
    assert fake_service.requests[1].current_group == "Элит Парфюм"
    assert fake_service.requests[1].current_subgroup is None
    assert fake_service.catalog == {
        "Для дома": ["Свечи"],
        "Элит Парфюм": ["Лицензия***", "Оригинал"],
    }
    assert details["ai_candidates"] == 3
    assert details["ai_filled_rows"] == 3
    assert details["ai_group_from_list"] == 2
    assert details["ai_subgroup_from_list"] == 2
    assert details["ai_subgroup_found"] == 1


@pytest.mark.asyncio
async def test_ai_fill_skips_when_service_fails() -> None:
    fake_service = MagicMock()
    fake_service.classify_products = MagicMock(
        side_effect=RuntimeError("ai down")
    )
    loader = _loader(fake_service)
    df = pd.DataFrame(
        {
            "Код": [1],
            "Наименование": ["Товар"],
            "Цена": [100.0],
            "category": [None],
            "subcategory": [None],
            "_not_fill_group": [True],
        }
    )
    supplier_data = pd.DataFrame(
        {
            "code": [1],
            "category": ["Группа"],
            "subcategory": ["Подгруппа"],
        }
    )
    details: dict[str, Any] = {}

    result = await loader._fill_missing_categories_with_ai(
        df, supplier_data, details
    )

    assert pd.isna(result.at[0, "category"])
    assert details["ai_error"] == "RuntimeError"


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

    # Повторный вызов должен использовать кэш в памяти.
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


def test_save_excel_marks_ai_sources_and_fills_cells(
    tmp_path: Path,
) -> None:
    input_file = tmp_path / "input.xlsx"
    output_file = tmp_path / "output.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "Код",
            "Наименование",
            "Цена",
            "Колонка4",
            "Колонка5",
            "Колонка6",
            "Колонка7",
            "Колонка8",
            "Колонка9",
            "Колонка10",
        ]
    )
    sheet.append([1, "Товар 1", 100, "", "", "", "", "", "", ""])
    sheet.append([2, "Товар 2", 200, "", "", "", "", "", "", ""])
    sheet.append([3, "Товар 3", 300, "", "", "", "", "", "", ""])
    workbook.save(input_file)

    loader = _loader(MagicMock())
    df = pd.DataFrame(
        {
            "Код": [1, 2, 3],
            "Наименование": ["Товар 1", "Товар 2", "Товар 3"],
            "Цена": [100, 200, 300],
            "category": ["Элит Парфюм", "Новая группа", "Обычная"],
            "subcategory": ["Лицензия***", "Новая подгруппа", "Обычная под"],
            "_group_ai_source": ["list", "found", None],
            "_subgroup_ai_source": ["list", "found", None],
            "_not_fill_group": [False, False, True],
        }
    )

    loader._save_to_excel_with_formatting(
        input_file, output_file, df, header_row=0
    )

    result = load_workbook(output_file).active
    assert result["K1"].value == "Группа товара"
    assert result["L1"].value == "Подгруппа"
    assert result["M1"].value == "Не заполнена группа"
    assert result["N1"].value == "Источник группы"
    assert result["O1"].value == "Источник подгруппы"

    assert result["K2"].value == "Элит Парфюм"
    assert result["L2"].value == "Лицензия***"
    assert result["N2"].value == "из списка"
    assert result["O2"].value == "из списка"
    assert result["K2"].fill.start_color.rgb.endswith("FFF2CC")
    assert result["L2"].fill.start_color.rgb.endswith("FFF2CC")

    assert result["K3"].value == "Новая группа"
    assert result["L3"].value == "Новая подгруппа"
    assert result["N3"].value == "найдено"
    assert result["O3"].value == "найдено"
    assert result["K3"].fill.start_color.rgb.endswith("C6EFCE")

    assert result["N4"].value is None
    assert result["O4"].value is None
    assert result["K4"].value == "Обычная"
    assert result["M4"].value is True


def test_neighbor_fill_skips_zero_price_empty_values() -> None:
    loader = _loader(MagicMock())
    df = pd.DataFrame(
        {
            "Код": [1, 2, 3, 4, 5, 6, 7],
            "Наименование": ["a", "b", "c", "d", "e", "f", "g"],
            "Цена": [0.0, 100.0, 0.0, 100.0, 100.0, 100.0, 0.0],
            "category": [
                None,
                None,
                None,
                "Элит Парфюм",
                None,
                "Элит Парфюм",
                None,
            ],
            "subcategory": [
                None,
                None,
                None,
                "Оригинал",
                None,
                "Оригинал",
                None,
            ],
        }
    )

    result = loader._fill_missing_data(df)

    # Строка между нулевыми ценами не должна заполняться пустыми строками.
    assert pd.isna(result.at[1, "category"])
    assert bool(result.at[1, "_not_fill_group"])
    # Строка между одинаковыми заполненными соседями заполняется.
    assert result.at[4, "category"] == "Элит Парфюм"
    assert result.at[4, "subcategory"] == "Оригинал"
    assert bool(result.at[4, "_filled_by_neighbors"])
    # Строки с нулевой ценой по-прежнему пустые.
    assert result.at[0, "category"] == ""
    assert result.at[2, "category"] == ""


@pytest.mark.asyncio
async def test_local_catalog_match_runs_before_ai() -> None:
    fake_service = FakeOpenAIService(
        [
            CategoryMatch(
                group="Элит Парфюм",
                subgroup="Aerin Lauder",
                group_source="list",
                subgroup_source="list",
            )
        ]
    )
    loader = _loader(fake_service)
    df = pd.DataFrame(
        {
            "Код": [1, 2, 3, 4],
            "Наименование": [
                "Montale Intense Cafe 100ml",
                "AERIN AMBER MUSK 100ml",
                "Montale Roses Musk 50ml",
                "Товар с нулевой ценой",
            ],
            "Цена": [100.0, 200.0, 50.0, 0.0],
            "category": [None, None, "Элит Парфюм", None],
            "subcategory": [None, None, None, None],
            "_not_fill_group": [True, True, True, True],
        }
    )
    supplier_data = pd.DataFrame(
        {
            "code": [1, 2, 3],
            "category": ["Элит Парфюм", "Элит Парфюм", "Для дома"],
            "subcategory": ["Montale", "Aerin Lauder", "Свечи"],
        }
    )
    details: dict[str, Any] = {}

    result = await loader._fill_missing_categories_with_ai(
        df, supplier_data, details
    )

    assert result.at[0, "category"] == "Элит Парфюм"
    assert result.at[0, "subcategory"] == "Montale"
    assert result.at[0, "_group_ai_source"] == "list"
    assert result.at[0, "_subgroup_ai_source"] == "list"

    assert result.at[2, "category"] == "Элит Парфюм"
    assert result.at[2, "subcategory"] == "Montale"
    assert result.at[2, "_subgroup_ai_source"] == "list"

    assert len(fake_service.requests) == 1
    assert fake_service.requests[0].name == "AERIN AMBER MUSK 100ml"
    assert result.at[1, "subcategory"] == "Aerin Lauder"
    assert pd.isna(result.at[3, "category"])

    assert details["ai_candidates"] == 3
    assert details["ai_local_matched"] == 2
    assert details["ai_requested"] == 1
    assert details["ai_filled_rows"] == 3
    assert details["not_fill_group"] == 1
