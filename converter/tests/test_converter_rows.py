import logging
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from common.exceptions.processing import ExcelProcessingError
from core.settings import settings
from services.converter_files import (
    _split_rows,
    convert_xlsx_to_xls,
)


def _prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_id: str
) -> None:
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "in" / file_id).write_bytes(b"xlsx")
    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "UPLOAD_DIR", "")
    monkeypatch.setattr(settings, "MAX_ROWS", 3)


def test_split_rows_into_sheets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Строки сверх лимита разбиваются на части, пишется WARNING."""
    monkeypatch.setattr(settings, "MAX_ROWS", 3)
    source = pd.DataFrame({"a": range(7)})

    with caplog.at_level(logging.WARNING):
        chunks = _split_rows(source, "rows-test")

    assert [len(chunk) for chunk in chunks] == [3, 3, 1]
    assert [c["a"].tolist() for c in chunks] == [
        [0, 1, 2],
        [3, 4, 5],
        [6],
    ]
    assert any(
        "Row limit exceeded" in r.getMessage()
        and getattr(r, "total_rows", None) == 7
        and getattr(r, "max_rows_per_sheet", None) == 3
        and getattr(r, "sheet_count", None) == 3
        and getattr(r, "file_id", None) == "rows-test"
        for r in caplog.records
        if r.levelno == logging.WARNING
    )


@pytest.mark.asyncio
async def test_conversion_writes_extra_sheets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """При превышении лимита конвертация пишет несколько листов."""
    file_id = "rows-test"
    _prepare(tmp_path, monkeypatch, file_id)
    source = pd.DataFrame({"a": range(7)})
    monkeypatch.setattr(pd, "read_excel", lambda path: source)

    with caplog.at_level(logging.WARNING):
        await convert_xlsx_to_xls(file_id)

    output = tmp_path / "out" / file_id
    assert output.exists()
    assert output.stat().st_size > 0
    assert list((tmp_path / "out").iterdir()) == [output]
    assert any(
        "Row limit exceeded" in r.getMessage()
        and getattr(r, "sheet_count", None) == 3
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_rows_within_limit_single_sheet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Если строк не больше лимита, пишется один лист без WARNING."""
    file_id = "rows-ok-test"
    _prepare(tmp_path, monkeypatch, file_id)
    source = pd.DataFrame({"a": [1, 2, 3]})
    monkeypatch.setattr(pd, "read_excel", lambda path: source)

    with caplog.at_level(logging.WARNING):
        await convert_xlsx_to_xls(file_id)

    output = tmp_path / "out" / file_id
    assert output.exists()
    assert output.stat().st_size > 0
    assert list((tmp_path / "out").iterdir()) == [output]
    assert not any(
        "Row limit exceeded" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_failed_write_leaves_no_output_or_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При ошибке записи не остаётся выходного и временного файлов."""
    file_id = "rows-fail-test"
    _prepare(tmp_path, monkeypatch, file_id)
    source = pd.DataFrame({"a": [1, 2, 3]})
    monkeypatch.setattr(pd, "read_excel", lambda path: source)

    def failing_to_excel(
        self: pd.DataFrame, writer: Any, **kwargs: Any
    ) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(pd.DataFrame, "to_excel", failing_to_excel)

    with pytest.raises(ExcelProcessingError):
        await convert_xlsx_to_xls(file_id)

    assert list((tmp_path / "out").iterdir()) == []
