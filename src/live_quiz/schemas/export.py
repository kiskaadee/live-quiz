"""Deterministic JSON Schema (.schema.json) exporter for DEF-01 and DEF-04 contracts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel

from live_quiz.schemas.contracts import Attempt, Evaluation, Questionnaire, Rubric

SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "questionnaire.schema.json": Questionnaire,
    "rubric.schema.json": Rubric,
    "attempt.schema.json": Attempt,
    "evaluation.schema.json": Evaluation,
}


def write_json_schemas(
    models: Mapping[str, type[BaseModel]], output_dir: Path
) -> list[Path]:
    """Write deterministic JSON Schema files for a mapping of filename -> BaseModel."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, model in models.items():
        target = output_dir / filename
        schema = model.model_json_schema()
        target.write_text(
            json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        written.append(target)
    return written


def export_json_schemas(output_dir: Path) -> list[Path]:
    """Write deterministic JSON Schema files for all four DEF-01 contracts."""
    return write_json_schemas(SCHEMA_MODELS, output_dir)
