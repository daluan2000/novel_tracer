from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .ontology import ENTITY_TYPES


class GraphError(ValueError):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


class GraphOutputLimitError(GraphError):
    def __init__(self):
        super().__init__("graph_model_output_limit", "模型输出达到上限，当前片段需要缩小或调整输出预算。")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SkipUnitsRequest(StrictModel):
    graph_version: str = Field(min_length=1, max_length=100)
    unit_ids: list[Annotated[str, Field(min_length=1, max_length=150)]] = Field(min_length=1, max_length=100)
    reason: str = Field(default="", max_length=1000)


EntityType = Enum("EntityType", {key: key for key in ENTITY_TYPES}, type=str)


class IndexAlias(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    segment: int = Field(ge=1)


class IndexEntity(IndexAlias):
    id: str = Field(min_length=1, max_length=12)
    type: EntityType
    aliases: list[IndexAlias] = Field(default_factory=list)

    model_config = ConfigDict(use_enum_values=True)


class IndexRelation(StrictModel):
    source: str
    target: str
    segment: int = Field(ge=1)


class IndexBatch(StrictModel):
    entities: list[IndexEntity] = Field(default_factory=list)
    relations: list[IndexRelation] = Field(default_factory=list)


class BuildRequest(StrictModel):
    mode: Literal["start", "resume", "rebuild"] = "start"
    job_id: str | None = None

    @model_validator(mode="after")
    def validate_job(self):
        if (self.mode == "resume") != (self.job_id is not None):
            raise ValueError("继续构建必须传 job_id；其他模式不允许传 job_id。")
        return self


class RevisionRequest(StrictModel):
    version: str = Field(min_length=1, max_length=64)


class MergeEntitiesRequest(RevisionRequest):
    entity_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=2)
    canonical_name: str = Field(min_length=1, max_length=100)
    replaces_correction_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_merge(self):
        if len(set(self.entity_ids)) != len(self.entity_ids):
            raise ValueError("不能重复选择同一实体。")
        self.canonical_name = self.canonical_name.strip()
        if not self.canonical_name:
            raise ValueError("请输入合并后的实体名称。")
        return self
