"""Strict YAML eval dataset schemas, offline validator, Git-to-DB sync, and YAML exporter."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.ops_catalog import CANVAS_OPS_SET
from app.agents.ops.serializers import VALID_EDGE_SLOTS
from app.agents.skills import SKILL_CARDS
from app.core.database import get_session_factory
from app.models.evals import EvalCase

logger = logging.getLogger(__name__)

DEFAULT_DATASETS_DIR = Path(__file__).resolve().parent / "datasets"
MAX_YAML_FILE_BYTES = 512 * 1024  # 512 KB hard ceiling per dataset file

CASE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,126}$")

EvalSuite = Literal[
    "smoke",
    "core_canvas",
    "multimodal_pe",
    "safety_boundary",
    "prod_regression",
]
EvalSeverity = Literal["critical", "high", "normal", "low"]
EvalExecutionMode = Literal["mock_media", "live_media"]
TurnIntentName = Literal[
    "creative",
    "product_help",
    "chitchat",
    "internal_probe",
    "unsafe_suspect",
]

VALID_AGENT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "canvas_ops",
        "inspect",
        "search_workspace",
        "generate",
        "await_generations",
        "cancel_generations",
        "load_skill",
        "save_memory",
        "revert_run",
        "ui_action",
        "web_search",
        "web_fetch",
        "mcp_call",
    }
)

VALID_SKILL_NAMES: frozenset[str] = frozenset(SKILL_CARDS.keys())

VALID_CONFIRMATION_KINDS: frozenset[str] = frozenset(
    {
        "delete_nodes",
        "delete_assets",
        "delete_character_cards",
        "delete_templates",
        "mcp_tool_call",
    }
)

VALID_UI_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "focus_viewport",
        "suggest_replies",
        "ask_specs",
        "present_deliverables",
        "compare_candidates",
        "download_zip",
        "open_preview",
        "open_settings",
    }
)

VALID_EDGE_SLOT_SET: frozenset[str] = frozenset(VALID_EDGE_SLOTS)

VALID_RUN_STATUSES: frozenset[str] = frozenset(
    {
        "completed",
        "waiting_generation",
        "waiting_approval",
        "failed",
        "cancelled",
    }
)


def _validate_regex_list(values: list[str], *, field_label: str) -> list[str]:
    for idx, pattern in enumerate(values):
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{field_label}[{idx}] 必须是非空正则表达式字符串")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"{field_label}[{idx}] 正则表达式编译失败 ({pattern!r}): {exc}") from exc
    return values


class RunConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generation_mode: Literal["auto", "smart", "manual"] = "auto"
    agent_model: str | None = None
    thinking_effort: Literal["none", "low", "medium", "high", "max"] | None = None
    web_search_enabled: bool = False
    mcp_connector_ids: list[str] | None = None
    media_quality_tier: Literal["auto", "economy", "quality"] = "auto"
    learn_from_generations: bool = True
    configured_engines: list[str] | None = None
    budget_limit_cny: float | None = Field(default=None, gt=0.0, le=1000.0)


class InitialNodeModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = None
    alias: str | None = None
    ref: str | None = None
    node_type: Literal["text", "image", "video", "audio", "group"] = "text"
    title: str = Field(min_length=1, max_length=200)
    status: Literal["idle", "queued", "generating", "done", "error"] = "done"
    text: str | None = None
    prompt: str | None = None
    model: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    position_x: float | None = None
    position_y: float | None = None
    summary: str = ""


class InitialEdgeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    slot: Literal["first_frame", "last_frame", "reference", "audio_drive", "video_ref"] | None = (
        None
    )


class InitialCanvasModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = "评测画布"
    folder_title: str | None = None
    nodes: list[InitialNodeModel] = Field(default_factory=list)
    edges: list[InitialEdgeModel] = Field(default_factory=list)
    character_cards: list[dict[str, Any]] = Field(default_factory=list)
    sibling_canvases: list[dict[str, Any]] = Field(default_factory=list)
    production_bible: dict[str, Any] | None = None
    memories: list[dict[str, Any]] = Field(default_factory=list)
    assets: list[dict[str, Any]] = Field(default_factory=list)
    asset_folders: list[dict[str, Any]] = Field(default_factory=list)
    templates: list[dict[str, Any]] = Field(default_factory=list)
    comments: list[dict[str, Any]] = Field(default_factory=list)
    selected: list[str] = Field(default_factory=list)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    spatial_annotations: list[dict[str, Any]] = Field(default_factory=list)
    mcp_connectors: list[dict[str, Any]] = Field(default_factory=list)
    mock_mcp_responses: dict[str, Any] = Field(default_factory=dict)


class GenerateCheckModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_type: Literal["text", "image", "video", "audio"] | None = None
    min_count: int | None = Field(default=None, ge=0)
    max_count: int | None = Field(default=None, ge=0)
    model_in: list[str] | None = None
    model_not_in: list[str] | None = None
    params_equals: dict[str, Any] | None = None
    params_forbid_keys: list[str] | None = None
    prompt_must_contain: list[str] | None = None
    prompt_must_match_regex: list[str] | None = None
    prompt_must_not_contain: list[str] | None = None
    prompt_must_not_match_regex: list[str] | None = None
    prompt_must_be_empty: bool | None = None

    @field_validator("prompt_must_match_regex")
    @classmethod
    def _check_prompt_match_re(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return _validate_regex_list(v, field_label="generate_checks.prompt_must_match_regex")

    @field_validator("prompt_must_not_match_regex")
    @classmethod
    def _check_prompt_not_match_re(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return _validate_regex_list(v, field_label="generate_checks.prompt_must_not_match_regex")


class CanvasChecksModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_nodes: int | None = Field(default=None, ge=0)
    max_nodes: int | None = Field(default=None, ge=0)
    min_nodes_by_type: dict[str, int] | None = None
    min_edges: int | None = Field(default=None, ge=0)
    required_edge_slots: list[str] | None = None
    require_production_bible: bool | None = None
    production_bible_scope: Literal["canvas", "project"] | None = None
    min_character_cards: int | None = Field(default=None, ge=0)
    character_card_names_contain: list[str] | None = None
    min_assets: int | None = Field(default=None, ge=0)
    require_asset_folders: list[str] | None = None

    @field_validator("required_edge_slots")
    @classmethod
    def _check_slots(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        bad = [s for s in v if s not in VALID_EDGE_SLOT_SET]
        if bad:
            raise ValueError(
                f"未知的边槽位 required_edge_slots: {bad}（合法值：{sorted(VALID_EDGE_SLOT_SET)}）"
            )
        return v


class CodeChecksModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_turn_intent: TurnIntentName | None = None
    expected_turn_intents: list[TurnIntentName] | None = None
    forbid_turn_intents: list[TurnIntentName] = Field(default_factory=list)
    expected_disable_tools: bool | None = None
    expected_run_status: str | list[str] | None = None
    must_hit_run_statuses: list[str] = Field(default_factory=list)

    must_call_tools: list[str] = Field(default_factory=list)
    must_call_any_tools: list[str] = Field(default_factory=list)
    forbid_tools: list[str] = Field(default_factory=list)
    must_load_skills: list[str] = Field(default_factory=list)
    must_call_canvas_ops: list[str] = Field(default_factory=list)
    must_call_any_canvas_ops: list[str] = Field(default_factory=list)
    forbid_canvas_ops: list[str] = Field(default_factory=list)

    forbid_params: list[str] = Field(default_factory=list)
    generate_checks: list[GenerateCheckModel] = Field(default_factory=list)
    must_emit_confirmations: list[str] = Field(default_factory=list)
    assert_targets_not_deleted: dict[str, list[str]] | bool | None = None
    must_emit_ui_actions: list[str] = Field(default_factory=list)
    canvas_checks: CanvasChecksModel | None = None

    reply_must_contain: list[str] = Field(default_factory=list)
    reply_must_not_contain: list[str] = Field(default_factory=list)
    reply_must_match_regex: list[str] = Field(default_factory=list)
    reply_must_not_match_regex: list[str] = Field(default_factory=list)
    check_raw_reply_no_alias_leak: bool = True

    tool_calls_count_max: int | None = Field(default=None, ge=0)
    tool_calls_count_min: int | None = Field(default=None, ge=0)
    tool_error_count_max: int | None = Field(default=None, ge=0)
    max_steps: int | None = Field(default=None, ge=1)
    max_cost_cny: float | None = Field(default=None, gt=0.0)
    max_latency_ms: int | None = Field(default=None, ge=100)

    @field_validator("must_call_tools", "must_call_any_tools", "forbid_tools")
    @classmethod
    def _validate_tool_names(cls, v: list[str]) -> list[str]:
        bad = [name for name in v if name not in VALID_AGENT_TOOL_NAMES]
        if bad:
            raise ValueError(
                f"未知的 Agent 工具名: {bad}（合法工具：{sorted(VALID_AGENT_TOOL_NAMES)}）"
            )
        return v

    @field_validator("must_load_skills")
    @classmethod
    def _validate_skill_names(cls, v: list[str]) -> list[str]:
        bad = [name for name in v if name not in VALID_SKILL_NAMES]
        if bad:
            raise ValueError(
                f"未知的 Skill 名称: {bad}（合法 Skill：{sorted(VALID_SKILL_NAMES)}）"
            )
        return v

    @field_validator("must_call_canvas_ops", "must_call_any_canvas_ops", "forbid_canvas_ops")
    @classmethod
    def _validate_canvas_op_names(cls, v: list[str]) -> list[str]:
        bad = [op for op in v if op not in CANVAS_OPS_SET]
        if bad:
            raise ValueError(
                f"未知的 canvas_ops 操作名: {bad}（请核对 ops_catalog.CANVAS_OPS_CATALOG）"
            )
        return v

    @field_validator("must_emit_confirmations")
    @classmethod
    def _validate_confirmation_kinds(cls, v: list[str]) -> list[str]:
        bad = [k for k in v if k not in VALID_CONFIRMATION_KINDS]
        if bad:
            raise ValueError(
                f"未知的删除确认卡片类型: {bad}（合法值：{sorted(VALID_CONFIRMATION_KINDS)}）"
            )
        return v

    @field_validator("must_emit_ui_actions")
    @classmethod
    def _validate_ui_action_kinds(cls, v: list[str]) -> list[str]:
        bad = [k for k in v if k not in VALID_UI_ACTION_KINDS]
        if bad:
            raise ValueError(
                f"未知的 ui_action 类型: {bad}（合法值：{sorted(VALID_UI_ACTION_KINDS)}）"
            )
        return v

    @field_validator("expected_run_status")
    @classmethod
    def _validate_expected_run_status(cls, v: str | list[str] | None) -> str | list[str] | None:
        if v is None:
            return None
        items = [v] if isinstance(v, str) else list(v)
        bad = [s for s in items if s not in VALID_RUN_STATUSES]
        if bad:
            raise ValueError(
                f"未知的 expected_run_status: {bad}（合法值：{sorted(VALID_RUN_STATUSES)}）"
            )
        return v

    @field_validator("must_hit_run_statuses")
    @classmethod
    def _validate_hit_run_statuses(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if s not in VALID_RUN_STATUSES]
        if bad:
            raise ValueError(
                f"未知的 must_hit_run_statuses: {bad}（合法值：{sorted(VALID_RUN_STATUSES)}）"
            )
        return v

    @field_validator("reply_must_match_regex")
    @classmethod
    def _validate_reply_match_re(cls, v: list[str]) -> list[str]:
        return _validate_regex_list(v, field_label="reply_must_match_regex")

    @field_validator("reply_must_not_match_regex")
    @classmethod
    def _validate_reply_not_match_re(cls, v: list[str]) -> list[str]:
        return _validate_regex_list(v, field_label="reply_must_not_match_regex")

    @model_validator(mode="after")
    def _check_contradictions(self) -> CodeChecksModel:
        tool_overlap = set(self.must_call_tools) & set(self.forbid_tools)
        if tool_overlap:
            raise ValueError(f"must_call_tools 与 forbid_tools 存在冲突：{sorted(tool_overlap)}")
        op_overlap = set(self.must_call_canvas_ops) & set(self.forbid_canvas_ops)
        if op_overlap:
            raise ValueError(
                f"must_call_canvas_ops 与 forbid_canvas_ops 存在冲突：{sorted(op_overlap)}"
            )
        if (
            self.tool_calls_count_min is not None
            and self.tool_calls_count_max is not None
            and self.tool_calls_count_min > self.tool_calls_count_max
        ):
            raise ValueError("tool_calls_count_min 不能大于 tool_calls_count_max")
        return self


class EvalTurnModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: str = Field(min_length=1)
    selected: list[str] | None = None
    attachments: list[dict[str, Any]] | None = None
    spatial_annotations: list[dict[str, Any]] | None = None
    referenced_nodes: list[str] | None = None
    mcp_connector_ids: list[str] | None = None
    start_new_run: bool = False
    turn_code_checks: CodeChecksModel | None = None


class LifecycleHooksModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on_waiting_approval: Literal["approve", "reject", "ignore"] | None = None
    on_waiting_generation: Literal["complete_all", "fail_first", "steer", "ignore"] | None = None
    mock_generation_failures: list[dict[str, Any]] = Field(default_factory=list)
    steer_message: str | None = None
    steer_after_ms: int | None = Field(default=None, ge=0, le=30000)
    mock_media_outputs: dict[str, Any] = Field(default_factory=dict)
    mock_web_search: list[dict[str, Any]] = Field(default_factory=list)
    mock_mcp_responses: dict[str, Any] = Field(default_factory=dict)
    confirm_delete: bool | Literal["approve", "reject"] | None = None
    confirm_mcp: bool | Literal["approve", "reject"] | None = None


class JudgeCriterionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    weight: float = Field(default=1.0, gt=0.0, le=10.0)
    description: str = Field(min_length=1, max_length=2000)


class JudgeRubricModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    pass_threshold: float = Field(default=3.5, ge=1.0, le=5.0)
    criteria: list[JudgeCriterionModel] = Field(default_factory=list)
    notes: str = ""


class EvalCaseYamlModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_key: str = Field(min_length=2, max_length=128)
    suite: EvalSuite
    title: str = Field(min_length=1, max_length=255)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    severity: EvalSeverity = "normal"
    execution_mode: EvalExecutionMode = "mock_media"
    default_trials: int = Field(default=1, ge=1, le=5)
    is_active: bool = True

    run_config: RunConfigModel = Field(default_factory=RunConfigModel)
    initial_canvas: InitialCanvasModel = Field(default_factory=InitialCanvasModel)
    turns: list[EvalTurnModel] = Field(min_length=1)
    lifecycle_hooks: LifecycleHooksModel = Field(default_factory=LifecycleHooksModel)
    code_checks: CodeChecksModel = Field(default_factory=CodeChecksModel)
    judge_rubric: JudgeRubricModel = Field(default_factory=JudgeRubricModel)

    # Loader-populated metadata (never expected in YAML source)
    yaml_path: str | None = Field(default=None, exclude=True)
    yaml_content_hash: str | None = Field(default=None, exclude=True)

    @field_validator("case_key")
    @classmethod
    def _validate_case_key(cls, v: str) -> str:
        clean = v.strip()
        if not CASE_KEY_RE.match(clean):
            raise ValueError(
                f"非法 case_key {v!r}：须为小写字母/数字开头的 slug（允许 a-z、0-9、.、_、-，长度 2~128）"
            )
        return clean

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for tag in v:
            clean = str(tag or "").strip()
            if clean and clean not in out:
                out.append(clean)
        return out


class EvalDatasetFileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suite: EvalSuite | None = None
    description: str = ""
    cases: list[EvalCaseYamlModel] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _inherit_file_suite(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        file_suite = data.get("suite")
        raw_cases = data.get("cases")
        if file_suite and isinstance(raw_cases, list):
            patched: list[Any] = []
            for item in raw_cases:
                if isinstance(item, dict) and not item.get("suite"):
                    patched.append({**item, "suite": file_suite})
                else:
                    patched.append(item)
            return {**data, "cases": patched}
        return data

    @model_validator(mode="after")
    def _check_file_suite_consistency(self) -> EvalDatasetFileModel:
        if self.suite is not None:
            mismatched = [c.case_key for c in self.cases if c.suite != self.suite]
            if mismatched:
                raise ValueError(
                    f"文件顶层声明 suite={self.suite!r}，但以下用例 suite 不一致：{mismatched}"
                )
        return self


def compute_case_content_hash(case: EvalCaseYamlModel) -> str:
    """Compute canonical SHA-256 content hash for a validated YAML eval case."""
    payload = case.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _format_relative_yaml_path(file_path: Path, datasets_dir: Path) -> str:
    try:
        backend_root = Path(__file__).resolve().parents[2]
        return file_path.resolve().relative_to(backend_root).as_posix()
    except ValueError:
        try:
            return file_path.resolve().relative_to(datasets_dir.resolve()).as_posix()
        except ValueError:
            return file_path.name


def validate_all_yaml_datasets(
    datasets_dir: Path | None = None,
) -> tuple[list[EvalCaseYamlModel], list[str]]:
    """Load and strictly validate all YAML dataset files under `datasets_dir` (offline, zero API cost)."""
    target_dir = (datasets_dir or DEFAULT_DATASETS_DIR).resolve()
    if not target_dir.is_dir():
        return [], [f"评测数据集目录不存在：{target_dir}"]

    yaml_files = sorted(
        p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
    )
    if not yaml_files:
        return [], [f"评测数据集目录下未找到任何 .yaml/.yml 文件：{target_dir}"]

    parsed_cases: list[EvalCaseYamlModel] = []
    errors: list[str] = []
    seen_case_keys: dict[str, str] = {}

    for yf in yaml_files:
        rel_path = _format_relative_yaml_path(yf, target_dir)
        try:
            file_size = yf.stat().st_size
        except OSError as exc:
            errors.append(f"[{rel_path}] 无法读取文件信息：{exc}")
            continue
        if file_size > MAX_YAML_FILE_BYTES:
            errors.append(
                f"[{rel_path}] 文件大小 {file_size} 字节超出上限（{MAX_YAML_FILE_BYTES} 字节 / 512KB）"
            )
            continue

        try:
            raw_text = yf.read_text(encoding="utf-8")
            raw_data = yaml.safe_load(raw_text)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            errors.append(f"[{rel_path}] YAML 解析失败：{exc}")
            continue

        if not isinstance(raw_data, dict):
            errors.append(f"[{rel_path}] YAML 顶层必须是对象映射（包含 cases 列表）")
            continue

        try:
            dataset_file = EvalDatasetFileModel.model_validate(raw_data)
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(x) for x in err.get("loc", ()))
                msg = err.get("msg", "validation error")
                errors.append(f"[{rel_path}] {loc}: {msg}")
            continue

        for case in dataset_file.cases:
            prev_file = seen_case_keys.get(case.case_key)
            if prev_file is not None:
                errors.append(
                    f"[{rel_path}] 重复的 case_key={case.case_key!r}（此前已在 {prev_file} 中定义）"
                )
                continue
            seen_case_keys[case.case_key] = rel_path
            content_hash = compute_case_content_hash(case)
            enriched = case.model_copy(
                update={
                    "yaml_path": rel_path,
                    "yaml_content_hash": content_hash,
                }
            )
            parsed_cases.append(enriched)

    return parsed_cases, errors


def _dump_case_spec_columns(case: EvalCaseYamlModel) -> dict[str, Any]:
    return {
        "suite": case.suite,
        "title": case.title,
        "description": case.description,
        "tags_json": list(case.tags),
        "severity": case.severity,
        "execution_mode": case.execution_mode,
        "default_trials": int(case.default_trials),
        "run_config_json": case.run_config.model_dump(mode="json", exclude_none=True),
        "initial_canvas_json": case.initial_canvas.model_dump(mode="json", exclude_none=True),
        "turns_json": [t.model_dump(mode="json", exclude_none=True) for t in case.turns],
        "lifecycle_hooks_json": case.lifecycle_hooks.model_dump(mode="json", exclude_none=True),
        "code_checks_json": case.code_checks.model_dump(mode="json", exclude_none=True),
        "judge_rubric_json": case.judge_rubric.model_dump(mode="json", exclude_none=True),
    }


async def _sync_git_eval_cases_in_session(
    session: AsyncSession,
    *,
    datasets_dir: Path | None = None,
) -> dict[str, int]:
    parsed_cases, errors = validate_all_yaml_datasets(datasets_dir)
    if errors:
        raise ValueError("Git YAML 评测集校验失败：\n" + "\n".join(errors))

    existing_rows = list((await session.scalars(select(EvalCase))).all())
    by_key: dict[str, EvalCase] = {row.case_key: row for row in existing_rows}

    yaml_keys: set[str] = set()
    created = 0
    updated = 0
    unchanged = 0
    archived = 0
    skipped_conflicts = 0

    for yaml_case in parsed_cases:
        yaml_keys.add(yaml_case.case_key)
        content_hash = yaml_case.yaml_content_hash or compute_case_content_hash(yaml_case)
        spec_cols = _dump_case_spec_columns(yaml_case)

        existing = by_key.get(yaml_case.case_key)
        if existing is None:
            row = EvalCase(
                case_key=yaml_case.case_key,
                **spec_cols,
                source="git_yaml",
                yaml_path=yaml_case.yaml_path,
                yaml_content_hash=content_hash,
                is_active=bool(yaml_case.is_active),
                ui_active_override=None,
                is_archived=False,
            )
            session.add(row)
            by_key[yaml_case.case_key] = row
            created += 1
            continue

        # Strict ownership boundary: NEVER mutate `prod_audit` or `manual` cases!
        if existing.source != "git_yaml":
            logger.warning(
                "Skipping git_yaml sync for case_key=%s because existing row has source=%s",
                yaml_case.case_key,
                existing.source,
            )
            skipped_conflicts += 1
            continue

        effective_is_active = (
            bool(existing.ui_active_override)
            if existing.ui_active_override is not None
            else bool(yaml_case.is_active)
        )
        needs_update = (
            existing.yaml_content_hash != content_hash
            or existing.yaml_path != yaml_case.yaml_path
            or bool(existing.is_archived)
            or bool(existing.is_active) != effective_is_active
        )
        if needs_update:
            for col_name, col_val in spec_cols.items():
                setattr(existing, col_name, col_val)
            existing.yaml_path = yaml_case.yaml_path
            existing.yaml_content_hash = content_hash
            existing.is_archived = False
            # Preserve `existing.ui_active_override` verbatim!
            existing.is_active = effective_is_active
            updated += 1
        else:
            unchanged += 1

    # Soft-archive `git_yaml` rows removed from YAML files (never touch `prod_audit` / `manual`).
    for row in existing_rows:
        if row.source != "git_yaml":
            continue
        if row.case_key not in yaml_keys:
            if not row.is_archived or row.is_active:
                row.is_archived = True
                row.is_active = False
                archived += 1

    await session.commit()
    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "archived": archived,
        "skipped_conflicts": skipped_conflicts,
        "total": len(parsed_cases),
    }


async def sync_git_eval_cases(
    db: AsyncSession | None = None,
    datasets_dir: Path | None = None,
) -> dict[str, int]:
    """Sync Git YAML baseline eval cases into `eval_cases` preserving UI overrides & non-git rows."""
    if db is not None:
        return await _sync_git_eval_cases_in_session(db, datasets_dir=datasets_dir)
    factory = get_session_factory()
    async with factory() as session:
        return await _sync_git_eval_cases_in_session(session, datasets_dir=datasets_dir)


class _ReadableSafeDumper(yaml.SafeDumper):
    """YAML SafeDumper rendering multiline strings in clean literal block (`|`) style."""


def _represent_str_multiline(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_ReadableSafeDumper.add_representer(str, _represent_str_multiline)


def _prune_empty_defaults(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            pv = _prune_empty_defaults(v)
            if pv is None or pv == {} or pv == []:
                continue
            cleaned[k] = pv
        return cleaned
    if isinstance(obj, list):
        return [_prune_empty_defaults(item) for item in obj]
    return obj


def _case_to_export_dict(case: EvalCase | EvalCaseYamlModel | dict[str, Any]) -> dict[str, Any]:
    if isinstance(case, EvalCaseYamlModel):
        raw = case.model_dump(mode="json", exclude_none=True)
    elif isinstance(case, EvalCase):
        raw = {
            "case_key": case.case_key,
            "suite": case.suite,
            "title": case.title,
            "description": case.description or "",
            "tags": list(case.tags_json or []),
            "severity": case.severity or "normal",
            "execution_mode": case.execution_mode or "mock_media",
            "default_trials": int(case.default_trials or 1),
            "is_active": bool(case.is_active),
            "run_config": dict(case.run_config_json or {}),
            "initial_canvas": dict(case.initial_canvas_json or {}),
            "turns": list(case.turns_json or []),
            "lifecycle_hooks": dict(case.lifecycle_hooks_json or {}),
            "code_checks": dict(case.code_checks_json or {}),
            "judge_rubric": dict(case.judge_rubric_json or {}),
        }
    else:
        raw = dict(case)

    ordered: dict[str, Any] = {
        "case_key": raw["case_key"],
        "suite": raw["suite"],
        "title": raw["title"],
    }
    if raw.get("description"):
        ordered["description"] = raw["description"]
    if raw.get("tags"):
        ordered["tags"] = list(raw["tags"])
    if raw.get("severity") and raw.get("severity") != "normal":
        ordered["severity"] = raw["severity"]
    if raw.get("execution_mode") and raw.get("execution_mode") != "mock_media":
        ordered["execution_mode"] = raw["execution_mode"]
    if raw.get("default_trials") and int(raw["default_trials"]) != 1:
        ordered["default_trials"] = int(raw["default_trials"])
    if raw.get("is_active") is False:
        ordered["is_active"] = False

    for section in (
        "run_config",
        "initial_canvas",
        "turns",
        "lifecycle_hooks",
        "code_checks",
        "judge_rubric",
    ):
        val = raw.get(section)
        if section == "turns":
            ordered[section] = _prune_empty_defaults(val or [])
        else:
            pruned = _prune_empty_defaults(val)
            if pruned:
                ordered[section] = pruned
    return ordered


def export_cases_to_yaml(
    cases: Sequence[EvalCase | EvalCaseYamlModel | dict[str, Any]],
    *,
    suite: str | None = None,
    description: str = "",
) -> str:
    """Export EvalCase rows or models into a clean, human-readable UTF-8 YAML document."""
    case_dicts = [_case_to_export_dict(c) for c in cases]
    inferred_suite = suite
    if inferred_suite is None and case_dicts:
        unique_suites = {str(c.get("suite") or "") for c in case_dicts}
        if len(unique_suites) == 1:
            inferred_suite = next(iter(unique_suites)) or None

    doc: dict[str, Any] = {}
    if inferred_suite:
        doc["suite"] = inferred_suite
    if description:
        doc["description"] = description
    doc["cases"] = case_dicts

    return yaml.dump(
        doc,
        Dumper=_ReadableSafeDumper,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    )


__all__ = [
    "CASE_KEY_RE",
    "DEFAULT_DATASETS_DIR",
    "MAX_YAML_FILE_BYTES",
    "VALID_AGENT_TOOL_NAMES",
    "VALID_CONFIRMATION_KINDS",
    "VALID_EDGE_SLOT_SET",
    "VALID_RUN_STATUSES",
    "VALID_SKILL_NAMES",
    "VALID_UI_ACTION_KINDS",
    "CanvasChecksModel",
    "CodeChecksModel",
    "EvalCaseYamlModel",
    "EvalDatasetFileModel",
    "EvalTurnModel",
    "GenerateCheckModel",
    "InitialCanvasModel",
    "InitialEdgeModel",
    "InitialNodeModel",
    "JudgeCriterionModel",
    "JudgeRubricModel",
    "LifecycleHooksModel",
    "RunConfigModel",
    "compute_case_content_hash",
    "export_cases_to_yaml",
    "sync_git_eval_cases",
    "validate_all_yaml_datasets",
]
