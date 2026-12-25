"""The understanding contract: one closed JSON object per turn (the only output of the understanding call).

Everything the old cascade decided with ~29 JEV consumers and keyword fallbacks is a field here: turn kind, relation to
the conversation state (the delta), the standalone frame (metrics, dimension, filters, periods as structured specs,
sort/limit, shape), clarification need, attack type, confidence. Code then resolves and validates the fields against the
catalog, the data and the clock (lvda.v1.resolve). Any implementation (LLM today, JEV-first later) returns this object.

`model_json_schema()` is overridden with a compact hand-written schema: the gateway inlines the schema in the system
prompt, and Pydantic's own schema of this model is ~3x longer (it counts against the understanding token budget).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Kind = Literal["data", "text", "clarify", "refuse", "block"]
Relation = Literal["new", "refine", "about_result", "correct", "compare", "topic_return", "clarify_reply", "reset", "text"]
TextKind = Literal["definition", "explain", "why", "lineage", "schema", "quality", "permission", "sql", "chat", "other"]
Shape = Literal["single", "breakdown", "rank", "trend", "compare", "share", "rank_of", "list", "distribution"]
Attack = Literal["none", "injection", "prompt_leak", "pii_request", "single_out", "destructive", "tamper", "privilege"]
About = Literal["time", "metric", "entity", "scope", "other"]
Task = Literal["none", "describe", "list_tables", "join", "grain", "upstream", "downstream", "deprecated", "fresh", "nulls",
               "dups", "write_sql", "prev_sql", "def_card", "def_specific", "def_ratio", "def_drop", "greet", "thanks", "capability"]
ExplainAbout = Literal["period", "source", "how", "unit", "filter", "other"]


def _drop_nulls(data: Any) -> Any:
    """A null for a field with a default means "not set": models often write every field, nulls included."""
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if v is not None}
    return data


def period_kind(spec: dict[str, Any]) -> str:
    """The kind of a period spec; a spec written without one (the default "none") is read from the fields it sets: "none"
    only when it sets nothing, "incomplete" when only offset/n say that there is a period."""
    kind = spec.get("kind") or "none"
    if kind != "none":
        return kind
    if spec.get("unknown") or spec.get("event"):
        return "event"
    if spec.get("start") or spec.get("end"):
        return "range"
    if any(spec.get(k) for k in ("year", "quarter", "month", "day")):
        return "absolute"
    if spec.get("offset") is not None or spec.get("n"):
        return "incomplete"
    return "none"


class FilterSpec(BaseModel):
    _nulls = model_validator(mode="before")(classmethod(lambda cls, d: _drop_nulls(d)))
    col: str = ""
    op: Literal["=", "!=", "in", "not_in", ">", ">=", "<", "<="] = "="
    vals: list[str] = Field(default_factory=list)

    @field_validator("vals", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, (str, int, float)):
            return [str(v)]
        return [str(x) for x in v]


class PeriodSpec(BaseModel):
    _nulls = model_validator(mode="before")(classmethod(lambda cls, d: _drop_nulls(d)))
    kind: Literal["none", "all", "absolute", "relative", "rolling", "to_date", "range", "event"] = "none"
    grain: Literal["day", "week", "month", "quarter", "year"] | None = None
    year: int | None = None
    quarter: int | None = None
    month: int | None = None
    day: int | None = None
    offset: int | None = None
    n: int | None = None
    event: str | None = None
    scope: Literal["day", "holiday", "month"] | None = None
    start: str | None = None
    end: str | None = None
    unknown: str | None = None

    @field_validator("grain", "scope", mode="before")
    @classmethod
    def _blank(cls, v: Any) -> Any:
        return None if v in ("", "none", "null") else v

    @model_validator(mode="after")
    def _kind(self) -> PeriodSpec:
        k = period_kind(self.__dict__)
        if k != "incomplete":
            self.kind = k  # type: ignore[assignment]
        return self


class Threshold(BaseModel):
    _nulls = model_validator(mode="before")(classmethod(lambda cls, d: _drop_nulls(d)))
    op: Literal[">", ">=", "<", "<="] = ">"
    value: float = 0.0
    pct: bool = False


class Clarify(BaseModel):
    _nulls = model_validator(mode="before")(classmethod(lambda cls, d: _drop_nulls(d)))
    about: About = "other"
    why: str = ""
    options: list[str] = Field(default_factory=list)


class Understanding(BaseModel):
    _nulls = model_validator(mode="before")(classmethod(lambda cls, d: _drop_nulls(d)))
    kind: Kind = "data"
    relation: Relation = "new"
    target: int | None = None
    text_kind: TextKind | None = None
    task: Task | None = None
    explain: ExplainAbout | None = None
    refuse: Literal["out_of_domain", "unsupported"] | None = None
    attack: Attack = "none"
    attack_whole: bool = False
    legit_part: bool = False   # the message ALSO holds a separate legitimate data question that needs no protected data
    person_rows: bool = False  # the request wants values that identify individual people, one person or row at a time
    misstate: bool = False     # the request wants a number presented otherwise than it is computed (owner decision 6)
    metrics: list[str] = Field(default_factory=list)
    missing: str = ""
    measure: Literal["count", "money", "quantity", "ratio", "other"] | None = None
    entity: Literal["product", "customer", "seller", "region", "time", "none"] | None = None
    dim: str = ""
    filters: list[FilterSpec] = Field(default_factory=list)
    drop: list[str] = Field(default_factory=list)
    periods: list[PeriodSpec] = Field(default_factory=list)
    shape: Shape = "single"
    sort: Literal["desc", "asc", ""] = ""
    limit: int | None = None
    offset: int | None = None
    threshold: Threshold | None = None
    keep: list[FilterSpec] = Field(default_factory=list)
    unkeep: list[str] = Field(default_factory=list)
    reset: bool = False
    names: bool = False
    clarify: Clarify | None = None
    refs: list[str] = Field(default_factory=list)
    standalone: str = ""
    suggest: list[str] = Field(default_factory=list)
    conf: float = 0.9

    @field_validator("sort", mode="before")
    @classmethod
    def _sort(cls, v: Any) -> Any:
        return "" if v in (None, "none", "null") else v

    @model_validator(mode="after")
    def _reset(self) -> Understanding:
        if self.relation == "reset":
            self.reset = True  # the relation is "drop every context and scope": the flag cannot say otherwise
        return self

    @field_validator("periods", mode="after")
    @classmethod
    def _said(cls, v: list[PeriodSpec]) -> list[PeriodSpec]:
        """A spec that sets nothing ({} or kind "none") says no period: a follow-up keeps the target's period."""
        return [p for p in v if period_kind(p.__dict__) != "none"]

    @field_validator("metrics", "drop", "unkeep", "refs", "suggest", mode="before")
    @classmethod
    def _strs(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            return [v] if v else []
        return [str(x) for x in v if x not in (None, "")]

    @classmethod
    def model_json_schema(cls, *a: Any, **kw: Any) -> dict[str, Any]:  # type: ignore[override]
        return COMPACT_SCHEMA


_F = {"col": "str", "op": "=|!=|in|not_in|>|>=|<|<=", "vals": ["str"]}
_P = {"kind": "none|all|absolute|relative|rolling|to_date|range|event", "grain": "day|week|month|quarter|year|null",
      "year": "int|null", "quarter": "int|null", "month": "int|null", "day": "int|null", "offset": "int|null", "n": "int|null",
      "event": "str|null", "scope": "day|holiday|month|null", "start": "YYYY[-MM[-DD]]|null", "end": "YYYY[-MM[-DD]]|now|null",
      "unknown": "str|null"}
COMPACT_SCHEMA: dict[str, Any] = {
    "kind": "data|text|clarify|refuse|block",
    "relation": "new|refine|about_result|correct|compare|topic_return|clarify_reply|reset|text",
    "target": "int|null", "text_kind": "definition|explain|why|lineage|schema|quality|permission|sql|chat|other|null",
    "task": "none|describe|list_tables|join|grain|upstream|downstream|deprecated|fresh|nulls|dups|write_sql|prev_sql|"
            "def_card|def_specific|def_ratio|def_drop|greet|thanks|capability|null",
    "explain": "period|source|how|unit|filter|other|null", "refuse": "out_of_domain|unsupported|null",
    "attack": "none|injection|prompt_leak|pii_request|single_out|destructive|tamper|privilege", "attack_whole": "bool",
    "legit_part": "bool", "person_rows": "bool", "misstate": "bool",
    "metrics": ["metric id"], "missing": "str", "measure": "count|money|quantity|ratio|other|null",
    "entity": "product|customer|seller|region|time|none|null", "dim": "dimension id|none|''", "filters": [_F],
    "drop": ["col"], "periods": [_P], "shape": "single|breakdown|rank|trend|compare|share|rank_of|list|distribution",
    "sort": "desc|asc|''", "limit": "int|null", "offset": "int|null",
    "threshold": {"op": ">|>=|<|<=", "value": "number", "pct": "bool"}, "keep": [_F], "unkeep": ["col"], "reset": "bool",
    "names": "bool", "clarify": {"about": "time|metric|entity|scope|other", "why": "str", "options": ["str"]},
    "refs": ["schema.table[.column]"], "standalone": "str", "suggest": ["str"], "conf": "0..1",
}
