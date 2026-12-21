"""Схемы AI-сервиса подбора групп и подгрупп товаров."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


CategorySource = Literal["list", "found"]


class CategoryRequest(BaseModel):
    """Запрос на подбор группы и подгруппы для товара."""

    id: int
    name: str
    article: str | None = None
    current_group: str | None = None
    current_subgroup: str | None = None

    model_config = ConfigDict(from_attributes=True)


class CategoryMatch(BaseModel):
    """Результат подбора группы и подгруппы."""

    group: str = Field(default="")
    subgroup: str = Field(default="")
    group_source: CategorySource | None = Field(default=None)
    subgroup_source: CategorySource | None = Field(default=None)
