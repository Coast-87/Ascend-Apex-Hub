from datetime import datetime
from math import isfinite
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)

Grade = Literal["L1", "L2", "UNVERIFIED"]
Enforcement = Literal["advice", "conditional_warn", "hard_ban", "protected_rule"]
ScopeMatch = Literal["MATCH", "NO_MATCH", "UNKNOWN"]
MAX_SEQUENCE = 2**63 - 1
ContextTag = Annotated[str, Field(min_length=1, max_length=96)]
ParamKey = Annotated[
    str,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_]*$"),
]
ParamValue = int | float | ContextTag
ShapeDimension = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
FAMILY_SLUG_PATTERN = r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"
MAX_FAMILY_SLUG_LENGTH = 63
FAMILY_FILE_PREFIX = "family-"
FamilySlug = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=MAX_FAMILY_SLUG_LENGTH, pattern=FAMILY_SLUG_PATTERN
    ),
]
FamilyTag = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)
]
FamilyExample = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]


def family_keyword_key(keyword: str) -> str:
    return normalize("NFKC", keyword).casefold()


class FamilyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: FamilySlug
    display_name: FamilyTag
    keywords: list[FamilyTag] = Field(min_length=1, max_length=32)
    template: str = Field(min_length=1, max_length=65_536)
    examples: list[FamilyExample] = Field(default_factory=list, max_length=16)

    @field_validator("display_name", "keywords", "template", "examples")
    @classmethod
    def validate_text(cls, value):
        values = [value] if isinstance(value, str) else value
        for text in values:
            if "\x00" in text:
                raise ValueError("Family text cannot contain a null character")
            text.encode("utf-8")
        return value

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, value: list[str]) -> list[str]:
        keywords = {family_keyword_key(keyword): keyword for keyword in value}
        if len(keywords) != len(value):
            raise ValueError("Family keywords must be distinct")
        return [keywords[key] for key in sorted(keywords)]

    @field_validator("template")
    @classmethod
    def validate_template_size(cls, value: str) -> str:
        if not value.strip() or len(value.encode("utf-8")) > 65_536:
            raise ValueError("Family template must contain text and fit within 64 KiB")
        return value


class ReleaseEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    entry_id: UUID
    revision: int = Field(gt=0, le=MAX_SEQUENCE)
    payload: dict[str, JsonValue] = Field(max_length=64)
    grade: Grade
    enforcement: Enforcement = "advice"
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=100)

    @field_validator("evidence_ids")
    @classmethod
    def order_evidence_ids(cls, value: list[UUID]) -> list[UUID]:
        return sorted(set(value))


class ManifestEntry(BaseModel):
    entry_id: UUID
    revision: int
    content_hash: str


class ManifestFile(BaseModel):
    id: str
    path: str
    sha256: str
    size: int


class ManifestSignature(BaseModel):
    algorithm: Literal["Ed25519"] = "Ed25519"
    key_id: str
    value: str


class ManifestFamily(BaseModel):
    slug: FamilySlug
    display_name: str
    revision: int
    keywords: list[str]
    examples: list[str]
    content_hash: str
    template_file_id: str


class FamilyRegistry(BaseModel):
    release: int
    items: list[ManifestFamily]


class ReleaseManifest(BaseModel):
    schema_version: Literal[1] = 1
    renderer_version: Literal[1] = 1
    offline_scope: Literal["general"] | None = None
    space_id: UUID
    release_seq: int
    parent_seq: int | None
    policy_version: int
    invalidation_epoch: int
    entries: list[ManifestEntry]
    files: list[ManifestFile]
    families: list[ManifestFamily] = Field(default_factory=list)
    manifest_hash: str
    signature: ManifestSignature | None = None


class HeadStatus(BaseModel):
    head_seq: int = 0
    invalidation_epoch: int = 0


class RevisionInvalidation(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    epoch: int
    entry_id: UUID
    revision: int
    reason: str
    created_at: datetime


class InvalidationPage(BaseModel):
    invalidation_epoch: int
    items: list[RevisionInvalidation]
    next_after_epoch: int | None


class SearchContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    soc: ContextTag | None = None
    arch: ContextTag | None = None
    cann: ContextTag | None = None
    operator: ContextTag | None = None
    family: ContextTag | None = None
    dtype: ContextTag | None = None
    format: ContextTag | None = None
    layout: ContextTag | None = None
    total_bytes: int | None = Field(default=None, ge=0, le=2**53)
    shape: list[ShapeDimension] | None = Field(
        default=None, min_length=1, max_length=12
    )
    params: dict[ParamKey, ParamValue] = Field(default_factory=dict, max_length=32)
    error_codes: list[ContextTag] = Field(default_factory=list, max_length=16)
    purpose: Literal["startup", "optimize", "bottleneck", "verification"] | None = None

    @field_validator("params", mode="before")
    @classmethod
    def validate_params(cls, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("Scope params must be a JSON object")
        for key, item in value.items():
            if isinstance(item, bool):
                raise ValueError(f"Scope param '{key}' cannot be boolean")
            if isinstance(item, float) and not isfinite(item):
                raise ValueError(f"Scope param '{key}' must be finite")
        return value


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    release: int = Field(gt=0, le=MAX_SEQUENCE)
    query: str = Field(default="", max_length=500)
    context: SearchContext = Field(default_factory=SearchContext)
    limit: int = Field(default=20, ge=1, le=50)
    cursor: int = Field(default=0, ge=0)


class SearchHit(BaseModel):
    entry: ReleaseEntry
    scope_match: ScopeMatch


class SearchResult(BaseModel):
    release: int
    items: list[SearchHit]
    next_cursor: int | None
