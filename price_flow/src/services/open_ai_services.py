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
import difflib
import hashlib
import json
import re
import unicodedata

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
        web_search_enabled: bool | None = None,
        web_search_model: str | None = None,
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
            web_search_enabled: Использовать веб-поиск DeepSeek для брендов.
            web_search_model: Модель для запросов с веб-поиском.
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
        self.web_search_enabled = (
            ai_settings.openai_web_search_enabled
            if web_search_enabled is None
            else web_search_enabled
        )
        self.web_search_model = (
            ai_settings.openai_web_search_model
            if web_search_model is None
            else web_search_model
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
                "web_search_enabled": self.web_search_enabled,
                "web_search_model": self.web_search_model,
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
        normalized = unicodedata.normalize("NFKD", normalized)
        normalized = "".join(
            char for char in normalized if not unicodedata.combining(char)
        )
        normalized = re.sub(r"[^\w\s]+", " ", normalized)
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
        return f"openai:category:v3:{digest}"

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
        """Форматирует справочник валидных категорий для промпта.

        Крупные группы (например, «Элит Парфюм» с тысячами брендов) не
        перечисляются целиком: модель определяет бренд, а соответствие
        бренда валидной подгруппе проверяется локально.
        """
        lines: list[str] = []
        for category in sorted(catalog):
            subcategories = sorted(
                {sub.strip() for sub in catalog[category] if sub.strip()}
            )
            if not subcategories:
                continue
            if len(subcategories) <= 30:
                lines.append(f"{category}: {'; '.join(subcategories)}")
            else:
                lines.append(
                    f"{category}: подгруппа = бренд "
                    f"({len(subcategories)} брендов; "
                    "проверяются автоматически)"
                )
        return "\n".join(lines)

    @staticmethod
    def _build_brand_index(
        catalog: dict[str, list[str]],
    ) -> dict[str, list[tuple[str, str, str]]]:
        """Строит индекс валидных брендов по первому слову."""
        index: dict[str, list[tuple[str, str, str]]] = {}
        seen: set[tuple[str, str, str]] = set()
        for category, subcategories in catalog.items():
            for subcategory in subcategories:
                name = subcategory.strip()
                aliases = [name]
                if " - " in name:
                    aliases.append(name.split(" - ", 1)[0].strip())
                for alias in aliases:
                    brand_norm = OpenAIService._norm(alias)
                    if len(brand_norm) < 3:
                        continue
                    key = (brand_norm, category, name)
                    if brand_norm in {"fake", "no", "you"}:
                        continue
                    if key in seen:
                        continue
                    seen.add(key)
                    first_token = brand_norm.split(" ", 1)[0]
                    index.setdefault(first_token, []).append(key)
        for entries in index.values():
            entries.sort(key=lambda item: len(item[0]), reverse=True)
        return index

    def _match_local_brand(
        self,
        request: CategoryRequest,
        brand_index: dict[str, list[tuple[str, str, str]]],
    ) -> CategoryMatch | None:
        """Ищет валидный бренд из каталога в начале наименования."""
        name_norm = self._norm(request.name)
        if not name_norm:
            return None
        wanted_group = (
            self._norm(request.current_group) if request.current_group else ""
        )
        name_tokens = name_norm.split()

        first_token = name_tokens[0]
        candidate_keys = [first_token]
        for known_token in brand_index:
            if known_token == first_token:
                continue
            if known_token[:1] != first_token[:1]:
                continue
            if abs(len(known_token) - len(first_token)) > 1:
                continue
            if (
                difflib.SequenceMatcher(None, first_token, known_token).ratio()
                >= 0.8
            ):
                candidate_keys.append(known_token)

        matches: list[tuple[int, str, str, str]] = []
        for key in candidate_keys:
            for brand_norm, category, subgroup in brand_index.get(key, []):
                if wanted_group and self._norm(category) != wanted_group:
                    continue
                brand_tokens = brand_norm.split()
                token_count = len(brand_tokens)
                if len(name_tokens) < token_count:
                    continue
                title_prefix = " ".join(name_tokens[:token_count])
                if title_prefix == brand_norm:
                    score = 1000 + len(brand_norm)
                else:
                    ratio = difflib.SequenceMatcher(
                        None, title_prefix, brand_norm
                    ).ratio()
                    if ratio < 0.84 or len(brand_tokens) < 2:
                        continue
                    score = int(ratio * 100)
                matches.append((score, brand_norm, category, subgroup))
        if not matches:
            return None
        matches.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
        _, _, category, subgroup = matches[0]
        return CategoryMatch(
            group=category,
            subgroup=subgroup,
            group_source="list",
            subgroup_source="list",
        )

    def _match_subgroup_in_map(
        self,
        candidate: str,
        subcategory_map: dict[str, tuple[str, str]],
    ) -> str | None:
        """Ищет подгруппу в каталоге (точно, по префиксу/токенам/опечатке)."""
        norm = self._norm(candidate)
        if not norm:
            return None
        if norm in subcategory_map:
            return subcategory_map[norm][1]
        if len(norm) < 3:
            return None

        tokens = set(norm.split())
        best: tuple[int, str] | None = None
        fuzzy_keys: list[str] = []
        for key, (_, subcategory_name) in subcategory_map.items():
            if len(key) < 3:
                continue
            score = 0
            if norm.startswith(key + " ") or key.startswith(norm + " "):
                score = 800 + len(key)
            else:
                key_tokens = set(key.split())
                if tokens and (
                    tokens.issubset(key_tokens) or key_tokens.issubset(tokens)
                ):
                    score = 600 + int(
                        len(tokens & key_tokens)
                        / max(len(tokens | key_tokens), 1)
                        * 100
                    )
                elif key[:1] == norm[:1]:
                    fuzzy_keys.append(key)
            if score and (best is None or score > best[0]):
                best = (score, subcategory_name)

        if best is not None:
            return best[1]

        for key in fuzzy_keys:
            if abs(len(key) - len(norm)) > max(3, len(norm) // 3):
                continue
            ratio = difflib.SequenceMatcher(None, norm, key).ratio()
            if ratio >= 0.84:
                score = int(ratio * 400)
                if best is None or score > best[0]:
                    best = (score, subcategory_map[key][1])
        return best[1] if best is not None else None

    def _find_catalog_pair(
        self,
        candidate: str,
        lookup: CatalogLookup,
    ) -> tuple[str, str] | None:
        """Ищет пару группа/подгруппа по подгруппе во всём каталоге."""
        categories, subcategories = lookup
        norm = self._norm(candidate)
        if not norm:
            return None
        for category_norm, sub_map in subcategories.items():
            if norm in sub_map:
                return categories[category_norm], sub_map[norm][1]
        if len(norm) < 3:
            return None
        best: tuple[int, str, str] | None = None
        for category_norm, sub_map in subcategories.items():
            matched = self._match_subgroup_in_map(candidate, sub_map)
            if matched is None:
                continue
            for key, (_, sub_name) in sub_map.items():
                if sub_name == matched:
                    if best is None or len(key) > best[0]:
                        best = (
                            len(key),
                            categories[category_norm],
                            sub_name,
                        )
                    break
        if best is None:
            return None
        return best[1], best[2]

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

        candidates = [c for c in (subgroup_raw, subgroup_suggestion) if c]
        for candidate in candidates:
            matched = (
                self._match_subgroup_in_map(candidate, subcategory_map)
                if subcategory_map
                else None
            )
            if matched:
                chosen_subgroup = matched
                subgroup_source = "list"
                break

        if not chosen_subgroup:
            for candidate in candidates:
                pair = self._find_catalog_pair(candidate, lookup)
                if pair:
                    chosen_group, chosen_subgroup = pair
                    group_source = "list"
                    subgroup_source = "list"
                    break

        if not chosen_subgroup:
            if subgroup_suggestion:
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

    @staticmethod
    def _extract_json_object(response_content: str) -> Any:
        """Извлекает JSON-объект из ответа модели (в т.ч. в ```-блоке)."""
        content = response_content.strip()
        if content.startswith("```"):
            content = content[3:].strip()
            if content.lower().startswith("json"):
                content = content[4:].strip()
            if content.endswith("```"):
                content = content[:-3].strip()
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            start = content.find("{")
            end = content.rfind("}")
            if start != -1 and end > start:
                return json.loads(content[start : end + 1])
            raise

    def _parse_api_response(
        self,
        response_content: str,
        requests: list[CategoryRequest],
        lookup: CatalogLookup,
    ) -> list[CategoryMatch]:
        """Парсит и валидирует ответ модели."""
        try:
            data = self._extract_json_object(response_content)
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
        brand_index = self._build_brand_index(catalog)
        catalog_hash = hashlib.sha256(catalog_text.encode("utf-8")).hexdigest()

        results: list[CategoryMatch | None] = [None] * len(requests)
        pending: list[int] = []
        keys: dict[int, str] = {}
        local_matched = 0

        for position, request in enumerate(requests):
            local_match = self._match_local_brand(request, brand_index)
            if local_match is not None:
                results[position] = local_match
                local_matched += 1
                continue
            key = self._generate_cache_key(request, catalog_hash)
            keys[position] = key
            cached = await self._get_cached(key)
            if cached is not None:
                results[position] = cached
            else:
                pending.append(position)

        if local_matched:
            logger.info(
                "OpenAI category local catalog matches",
                extra={
                    "local_matched": local_matched,
                    "total_requests": len(requests),
                },
            )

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

    def _call_ai_api(
        self,
        messages: Any,
        use_web_search: bool,
    ) -> Any:
        """Выполняет запрос к API с веб-поиском или без него."""
        client = self._get_client()
        if use_web_search:
            return client.chat.completions.create(
                model=self.web_search_model or self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=max(self.max_tokens, 6000),
                extra_body={"tools": [{"type": "deepseek_web_search"}]},
            )
        return client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            response_format={"type": "json_object"},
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

        use_web_search = self.web_search_enabled
        logger.info(
            "Starting OpenAI category match API call",
            extra={
                "items_count": len(requests),
                "model": (
                    self.web_search_model or self.model
                    if use_web_search
                    else self.model
                ),
                "web_search_enabled": use_web_search,
            },
        )
        try:
            user_prompt = self._build_user_prompt(requests, catalog_text)
            messages = [
                {"role": "system", "content": self._get_system_prompt()},
                {"role": "user", "content": user_prompt},
            ]
            try:
                response = self._call_ai_api(messages, use_web_search)
            except APIError as error:
                status_code = getattr(error, "status_code", None)
                if use_web_search and status_code in {400, 404, 422}:
                    logger.warning(
                        "Web search request rejected, retrying without it",
                        extra={
                            "status_code": status_code,
                            "error_type": type(error).__name__,
                        },
                    )
                    response = self._call_ai_api(messages, False)
                else:
                    raise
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
            "Твоя задача — определить бренд (марку/производителя), группу "
            "(категорию) и подгруппу товара по его названию и артикулу.\n"
            "Правила:\n"
            "1. Сначала определи официальный бренд товара. Если доступен "
            "веб-поиск (deepseek_web_search), обязательно используй его, "
            "когда бренд не очевиден из названия. Не путай бренд с названием "
            "аромата или линейки (например, GREEN TEA LYCHEE LIME — это "
            "Elizabeth Arden, а CEDAR BLUE — 1907).\n"
            "2. Группа должна быть СТРОГО из списка валидных групп. Не "
            "придумывай новые группы: для парфюмерии это обычно "
            "«Элит Парфюм».\n"
            "3. Если в списке для группы перечислены подгруппы — выбери "
            "подходящую подгруппу ТОЧНЫМ значением из списка в поле "
            "'subgroup'.\n"
            "4. Если у группы указано 'подгруппа = бренд', верни точное имя "
            "этой группы в 'group', пустую строку '' в 'subgroup' и "
            "официальное название бренда в 'subgroup_suggestion' (без слов "
            "ПАРФЮМ, PERFUME, PARFUM, EDT и т.п.).\n"
            "5. Поле 'group_suggestion' оставляй null, если подходящая "
            "группа есть в списке.\n"
            "6. Каждый товар обрабатывай независимо: не копируй бренд из "
            "соседних товаров. Название аромата может совпадать с названием "
            "другого бренда — проверяй через веб-поиск, какой бренд выпустил "
            "именно этот аромат.\n"
            "7. Указывай полное официальное название бренда, включая слова "
            "Fragrances, Parfums, Perfume и т.п., если они являются частью "
            "бренда.\n"
            "8. Не добавляй пояснения и markdown — только JSON-объект.\n"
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
            "(формат 'Группа: подгруппа1; подгруппа2' или "
            "'Группа: подгруппа = бренд (N брендов)'):\n"
            f"{catalog_text}\n\n"
            "ТОВАРЫ ДЛЯ КЛАССИФИКАЦИИ:\n"
            f"{items_json}\n\n"
            "Для каждого товара определи бренд отдельно (используй "
            "веб-поиск при необходимости, не переноси бренд с других "
            "товаров), выбери валидную группу из списка; для группы "
            "'подгруппа = бренд' укажи бренд в 'subgroup_suggestion'. "
            "Сохрани id каждого товара без изменений."
        )


def get_open_ai_service() -> OpenAIService:
    """Dependency для получения экземпляра OpenAIService."""
    return OpenAIService()
