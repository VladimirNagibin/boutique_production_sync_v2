"""
Сервис для подбора групп и подгрупп товаров через OpenAI-совместимый API.

Используется для товаров прайс-листа, у которых не удалось определить
группу/подгруппу правилами. В первую очередь модель выбирает значения
из списка валидных категорий (supplier_product_codes), а при отсутствии
подходящих вариантов предлагает новые значения на основе своих знаний
(аналог поиска в интернете).
"""

from __future__ import annotations

import asyncio
import hashlib
import json

from functools import partial
from typing import TYPE_CHECKING, Any

from openai import APIConnectionError, APIError, OpenAI, RateLimitError

from core.logger import get_logger
from core.settings import settings
from schemas.open_ai_schemas import CategoryMatch


if TYPE_CHECKING:
    from schemas.open_ai_schemas import CategoryRequest, CategorySource


logger = get_logger(__name__)

DEFAULT_MODEL = "deepseek-chat"
DEFAULT_TEMPERATURE = 0.1
MAX_TOKENS = 2000
DEFAULT_CACHE_TTL = 60 * 60 * 24 * 14

CatalogLookup = tuple[
    dict[str, str],
    dict[str, dict[str, tuple[str, str]]],
]


class OpenAIService:
    """
    Сервис для взаимодействия с OpenAI-совместимыми API (например, DeepSeek).
    Подбирает группы и подгруппы товаров по списку валидных категорий.
    """

    def __init__(
        self,
        redis_client: Any | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_ttl: int | None = None,
        batch_size: int | None = None,
        max_concurrency: int | None = None,
        mock_mode: bool | None = None,
    ) -> None:
        """
        Инициализация сервиса OpenAI.

        Args:
            redis_client: Асинхронный клиент Redis (опционально).
            api_key: API ключ (если None, берется из настроек).
            base_url: Базовый URL API (если None, берется из настроек).
            model: Модель для использования.
            temperature: Температура генерации (0.0 - 1.0).
            max_tokens: Максимальное количество токенов в ответе.
            cache_ttl: Время жизни кэша в секундах.
            batch_size: Количество товаров в одном запросе.
            max_concurrency: Максимум параллельных запросов.
            mock_mode: Режим без реальных вызовов API.
        """
        ai_settings = settings.ai
        self.redis_client = redis_client
        self.api_key = api_key or ai_settings.openai_api_key
        self.base_url = base_url or ai_settings.openai_base_url
        self.model = model or ai_settings.openai_model
        self.temperature = (
            ai_settings.openai_temperature
            if temperature is None
            else temperature
        )
        self.max_tokens = (
            ai_settings.openai_max_tokens if max_tokens is None else max_tokens
        )
        self.cache_ttl = (
            ai_settings.openai_cache_ttl if cache_ttl is None else cache_ttl
        )
        self.batch_size = (
            ai_settings.openai_batch_size if batch_size is None else batch_size
        )
        self.max_concurrency = (
            ai_settings.openai_max_concurrency
            if max_concurrency is None
            else max_concurrency
        )
        self.mock_mode = (
            ai_settings.openai_mock_mode if mock_mode is None else mock_mode
        )
        self._memory_cache: dict[str, CategoryMatch] = {}
        self._client: OpenAI | None = None

        if not self.mock_mode and not self.api_key:
            message = "API ключ не указан и не найден в настройках."
            raise ValueError(message)

        logger.info(
            "OpenAI service initialized",
            extra={
                "model": self.model,
                "base_url": self.base_url,
                "temperature": self.temperature,
                "mock_mode": self.mock_mode,
                "batch_size": self.batch_size,
            },
        )

    def _get_client(self) -> OpenAI:
        """Лениво создаёт клиент OpenAI."""
        if self._client is None:
            self._client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
            )
        return self._client

    @staticmethod
    def _norm(value: str) -> str:
        """Нормализует строку для сравнения значений каталога."""
        normalized = value.strip().lower().replace("ё", "е")
        return " ".join(normalized.split())

    @staticmethod
    def _clean_value(value: Any) -> str:
        """Приводит значение из ответа модели к строке."""
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    def _generate_cache_key(
        self,
        request: CategoryRequest,
        catalog_hash: str,
    ) -> str:
        """Генерирует уникальный ключ кэша на основе входных данных."""
        payload = (
            f"{request.name}|{request.article or ''}|"
            f"{request.current_group or ''}|"
            f"{request.current_subgroup or ''}|{catalog_hash}"
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return f"openai:category:{digest}"

    @staticmethod
    def _build_catalog_lookup(
        catalog: dict[str, list[str]],
    ) -> CatalogLookup:
        """Строит нормализованный справочник валидных групп и подгрупп."""
        categories: dict[str, str] = {}
        subcategories: dict[str, dict[str, tuple[str, str]]] = {}
        for category, subcategories_list in catalog.items():
            category_name = category.strip()
            category_norm = OpenAIService._norm(category_name)
            if not category_norm:
                continue
            categories[category_norm] = category_name
            for subcategory in subcategories_list:
                subcategory_name = subcategory.strip()
                subcategory_norm = OpenAIService._norm(subcategory_name)
                if not subcategory_norm:
                    continue
                subcategories.setdefault(category_norm, {})[
                    subcategory_norm
                ] = (category_name, subcategory_name)
        return categories, subcategories

    @staticmethod
    def _format_catalog(catalog: dict[str, list[str]]) -> str:
        """Форматирует справочник валидных категорий для промпта."""
        lines: list[str] = []
        for category in sorted(catalog):
            subcategories = sorted(
                {sub.strip() for sub in catalog[category] if sub.strip()}
            )
            if not subcategories:
                continue
            lines.append(f"{category}: {'; '.join(subcategories)}")
        return "\n".join(lines)

    def _resolve_match(
        self,
        raw_item: dict[str, Any],
        lookup: CatalogLookup,
    ) -> CategoryMatch:
        """Валидирует ответ модели по справочнику и определяет источник."""
        categories, subcategories = lookup

        group_raw = self._clean_value(raw_item.get("group"))
        subgroup_raw = self._clean_value(raw_item.get("subgroup"))
        group_suggestion = self._clean_value(raw_item.get("group_suggestion"))
        subgroup_suggestion = self._clean_value(
            raw_item.get("subgroup_suggestion")
        )

        chosen_group = ""
        group_source: CategorySource | None = None
        group_norm = self._norm(group_raw)
        if group_norm and group_norm in categories:
            chosen_group = categories[group_norm]
            group_source = "list"
        elif group_suggestion:
            suggestion_norm = self._norm(group_suggestion)
            if suggestion_norm in categories:
                chosen_group = categories[suggestion_norm]
                group_source = "list"
            else:
                chosen_group = group_suggestion
                group_source = "found"
        elif group_raw:
            chosen_group = group_raw
            group_source = "found"

        chosen_subgroup = ""
        subgroup_source: CategorySource | None = None
        subcategory_map = (
            subcategories.get(self._norm(chosen_group), {})
            if group_source == "list"
            else {}
        )
        subgroup_norm = self._norm(subgroup_raw)
        if subgroup_norm and subgroup_norm in subcategory_map:
            _, chosen_subgroup = subcategory_map[subgroup_norm]
            subgroup_source = "list"
        elif subgroup_suggestion:
            suggestion_norm = self._norm(subgroup_suggestion)
            if suggestion_norm in subcategory_map:
                _, chosen_subgroup = subcategory_map[suggestion_norm]
                subgroup_source = "list"
            else:
                chosen_subgroup = subgroup_suggestion
                subgroup_source = "found"
        elif subgroup_raw:
            chosen_subgroup = subgroup_raw
            subgroup_source = "found"

        return CategoryMatch(
            group=chosen_group,
            subgroup=chosen_subgroup,
            group_source=group_source,
            subgroup_source=subgroup_source,
        )

    def _parse_api_response(
        self,
        response_content: str,
        requests: list[CategoryRequest],
        lookup: CatalogLookup,
    ) -> list[CategoryMatch]:
        """Парсит и валидирует ответ модели."""
        try:
            data = json.loads(response_content)
        except json.JSONDecodeError as error:
            logger.exception(
                "Failed to parse OpenAI category response as JSON",
                extra={"error_type": type(error).__name__},
            )
            raise

        if not isinstance(data, dict):
            message = "OpenAI response must be a JSON object"
            raise TypeError(message)

        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            message = "OpenAI response must contain 'items' list"
            raise TypeError(message)

        items_by_id: dict[int, dict[str, Any]] = {}
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            raw_id = raw_item.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
                continue
            try:
                item_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            items_by_id[item_id] = raw_item

        matches: list[CategoryMatch] = []
        for position, request in enumerate(requests):
            raw_item = items_by_id.get(request.id)
            if raw_item is None and len(raw_items) == len(requests):
                candidate = raw_items[position]
                if isinstance(candidate, dict):
                    raw_item = candidate
            matches.append(self._resolve_match(raw_item or {}, lookup))

        from_list = sum(
            1
            for match in matches
            if match.group_source == "list" or match.subgroup_source == "list"
        )
        found = sum(
            1
            for match in matches
            if match.group_source == "found"
            or match.subgroup_source == "found"
        )
        logger.info(
            "Parsed OpenAI category response",
            extra={
                "items_count": len(matches),
                "from_list": from_list,
                "found": found,
            },
        )
        return matches

    async def _get_cached(self, key: str) -> CategoryMatch | None:
        """Возвращает результат из кэша, если он есть."""
        cached = self._memory_cache.get(key)
        if cached is not None:
            return cached
        if self.redis_client is None:
            return None
        try:
            raw = await self.redis_client.get(key)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to read category match from cache",
                exc_info=True,
            )
            return None
        if not raw:
            return None
        try:
            match = CategoryMatch.model_validate_json(raw)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to parse cached category match",
                exc_info=True,
            )
            return None
        self._memory_cache[key] = match
        return match

    async def _store_cache(self, key: str, match: CategoryMatch) -> None:
        """Сохраняет непустой результат в кэш."""
        if not match.group and not match.subgroup:
            return
        self._memory_cache[key] = match
        if self.redis_client is None:
            return
        try:
            await self.redis_client.setex(
                key,
                self.cache_ttl,
                match.model_dump_json(),
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to save category match to cache",
                exc_info=True,
            )

    async def classify_products(
        self,
        requests: list[CategoryRequest],
        catalog: dict[str, list[str]],
    ) -> list[CategoryMatch]:
        """
        Подбирает группы и подгруппы для списка товаров.

        Args:
            requests: Список товаров для классификации.
            catalog: Справочник валидных категорий {группа: [подгруппы]}.

        Returns:
            Список результатов в порядке входного списка.
        """
        if not requests:
            return []

        catalog_text = self._format_catalog(catalog)
        lookup = self._build_catalog_lookup(catalog)
        catalog_hash = hashlib.sha256(catalog_text.encode("utf-8")).hexdigest()

        results: list[CategoryMatch | None] = [None] * len(requests)
        pending: list[int] = []
        keys: dict[int, str] = {}

        for position, request in enumerate(requests):
            key = self._generate_cache_key(request, catalog_hash)
            keys[position] = key
            cached = await self._get_cached(key)
            if cached is not None:
                results[position] = cached
            else:
                pending.append(position)

        if pending:
            if self.mock_mode:
                logger.warning(
                    "OpenAI mock mode enabled, category matches returned "
                    "empty",
                    extra={"pending_count": len(pending)},
                )
                for position in pending:
                    results[position] = CategoryMatch()
            else:
                await self._process_pending(
                    requests,
                    pending,
                    keys,
                    results,
                    catalog_text,
                    lookup,
                )

        return [
            result if result is not None else CategoryMatch()
            for result in results
        ]

    async def _process_pending(
        self,
        requests: list[CategoryRequest],
        pending: list[int],
        keys: dict[int, str],
        results: list[CategoryMatch | None],
        catalog_text: str,
        lookup: CatalogLookup,
    ) -> None:
        """Выполняет запросы к API пачками с ограничением параллельности."""
        semaphore = asyncio.Semaphore(self.max_concurrency)
        batches = [
            pending[start : start + self.batch_size]
            for start in range(0, len(pending), self.batch_size)
        ]

        async def process_batch(positions: list[int]) -> None:
            async with semaphore:
                batch = [requests[position] for position in positions]
                loop = asyncio.get_running_loop()
                try:
                    matches = await loop.run_in_executor(
                        None,
                        partial(
                            self._call_openai_api,
                            batch,
                            catalog_text,
                            lookup,
                        ),
                    )
                except Exception as error:
                    logger.error(
                        "OpenAI category batch failed",
                        extra={
                            "batch_size": len(batch),
                            "error_type": type(error).__name__,
                        },
                        exc_info=True,
                    )
                    matches = [CategoryMatch() for _ in batch]
                for position, match in zip(positions, matches, strict=True):
                    results[position] = match
                    if match.group or match.subgroup:
                        await self._store_cache(keys[position], match)

        await asyncio.gather(
            *(process_batch(positions) for positions in batches)
        )

    def _call_openai_api(
        self,
        requests: list[CategoryRequest],
        catalog_text: str,
        lookup: CatalogLookup,
    ) -> list[CategoryMatch]:
        """Синхронный вызов OpenAI-совместимого API."""
        if not requests:
            return []

        logger.info(
            "Starting OpenAI category match API call",
            extra={
                "items_count": len(requests),
                "model": self.model,
            },
        )
        try:
            user_prompt = self._build_user_prompt(requests, catalog_text)
            response = self._get_client().chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": self._get_system_prompt()},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                response_format={"type": "json_object"},
            )
            response_content = response.choices[0].message.content
            if not response_content:
                message = "Empty response from OpenAI API"
                raise ValueError(message)
            return self._parse_api_response(response_content, requests, lookup)
        except (APIConnectionError, RateLimitError, APIError) as error:
            logger.error(
                "OpenAI API error",
                extra={"error_type": type(error).__name__},
                exc_info=True,
            )
            raise
        except json.JSONDecodeError as error:
            logger.error(
                "JSON decode error in OpenAI response",
                extra={"error_type": type(error).__name__},
                exc_info=True,
            )
            raise

    @staticmethod
    def _get_system_prompt() -> str:
        """Возвращает системный промпт с инструкциями для модели."""
        return (
            "Ты эксперт по каталогизации товаров (парфюмерия, косметика, "
            "бытовая химия и др.).\n"
            "Твоя задача — определить группу (категорию) и подгруппу товара "
            "по его названию и артикулу.\n"
            "Правила:\n"
            "1. В запросе передан список ВАЛИДНЫХ групп и подгрупп из базы "
            "данных.\n"
            "2. СНАЧАЛА попытайся подобрать подходящую пару из этого списка. "
            "Если подходящая пара найдена — верни ТОЧНЫЕ названия из списка "
            "в полях 'group' и 'subgroup', а 'group_suggestion' и "
            "'subgroup_suggestion' оставь null.\n"
            "3. Если подходящей пары в списке НЕТ — опираясь на свои знания "
            "(аналог поиска в интернете), предложи логичные названия группы "
            "и подгруппы в полях 'group_suggestion' и 'subgroup_suggestion', "
            "а 'group' и 'subgroup' оставь пустыми ''.\n"
            "4. Если для товара указаны текущие группа/подгруппа — сохрани "
            "их и подбери недостающую часть. Для текущей группы выбирай "
            "подгруппу из валидного списка этой группы, если она есть.\n"
            "5. Не придумывай новые значения, если подходящая пара есть "
            "в списке.\n"
            "Верни строго JSON-объект:\n"
            '{"items": [{"id": 0, "group": "", "subgroup": "", '
            '"group_suggestion": null, "subgroup_suggestion": null}]}'
        )

    @staticmethod
    def _build_user_prompt(
        requests: list[CategoryRequest],
        catalog_text: str,
    ) -> str:
        """Формирует пользовательский промпт."""
        items = [
            {
                "id": request.id,
                "name": request.name,
                "article": request.article,
                "current_group": request.current_group,
                "current_subgroup": request.current_subgroup,
            }
            for request in requests
        ]
        items_json = json.dumps(items, ensure_ascii=False)
        return (
            "СПИСОК ВАЛИДНЫХ ГРУПП И ПОДГРУПП "
            "(формат 'Группа: подгруппа1; подгруппа2'):\n"
            f"{catalog_text}\n\n"
            "ТОВАРЫ ДЛЯ КЛАССИФИКАЦИИ:\n"
            f"{items_json}\n\n"
            "Для каждого товара верни точные значения из списка, если "
            "подходящая пара найдена, иначе предложи новые значения. "
            "Сохрани id каждого товара без изменений."
        )


def get_open_ai_service() -> OpenAIService:
    """Dependency для получения экземпляра OpenAIService."""
    return OpenAIService()
