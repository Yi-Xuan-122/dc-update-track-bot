"""工具注册表：Schema 校验、命名空间、可见性与版本快照。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

from src.chat.tool_src.tool_base import BaseTool
from src.llm.types import ImagePart
from src.tools.models import (
    Authority,
    Effect,
    ToolContext,
    ToolDefinition,
    ToolPolicy,
    ToolRunOutput,
    ToolSnapshot,
    ToolSource,
    ToolStatus,
)

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
Handler = Callable[[Mapping[str, Any], ToolContext], Awaitable[ToolRunOutput]]


class ToolRegistrationError(ValueError):
    pass


@dataclass(frozen=True)
class ToolRegistration:
    definition: ToolDefinition
    policy: ToolPolicy
    handler: Handler


class ToolRegistry:
    def __init__(
        self,
        *,
        schema_max_bytes: int = 128 * 1024,
        schema_max_depth: int = 32,
    ) -> None:
        self.schema_max_bytes = schema_max_bytes
        self.schema_max_depth = schema_max_depth
        self._items: dict[str, ToolRegistration] = {}

    def register(self, registration: ToolRegistration) -> None:
        definition = registration.definition
        if not _MODEL_NAME_RE.match(definition.name):
            raise ToolRegistrationError(f"工具名称非法: {definition.name}")
        if definition.name in self._items:
            raise ToolRegistrationError(f"工具名称冲突: {definition.name}")
        self._validate_schema(definition.input_schema)
        self._items[definition.name] = registration

    def register_local(self, tool: BaseTool) -> None:
        if not tool.name:
            raise ToolRegistrationError("本地工具缺少名称")
        declaration = tool.to_declaration()
        version = hashlib.sha1(
            json.dumps(declaration, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        definition = ToolDefinition(
            name=tool.name,
            description=tool.description,
            input_schema=declaration["parameters"],
            source=ToolSource.LOCAL,
            internal_name=f"local:{tool.name}",
            version=version,
        )
        policy = ToolPolicy(
            authority=Authority(tool.authority),
            effect=Effect(tool.effect),
            allowed_in_dm=tool.allowed_in_dm,
            requires_admin=tool.requires_admin,
            required_permissions=tuple(tool.required_permissions),
            concurrent_safe=tool.concurrent_safe,
        )

        async def handler(
            arguments: Mapping[str, Any], context: ToolContext
        ) -> ToolRunOutput:
            result = await tool.execute(
                **dict(arguments),
                _context_guild_id=context.guild_id,
                _tool_context=context,
            )
            return _coerce_output(result)

        self.register(ToolRegistration(definition, policy, handler))

    def register_mcp(
        self,
        *,
        server_id: str,
        original_name: str,
        description: str,
        input_schema: dict[str, Any],
        policy: ToolPolicy,
        handler: Handler,
        version: str,
    ) -> str:
        model_name = _mcp_alias(server_id, original_name, self._items)
        definition = ToolDefinition(
            name=model_name,
            description=description,
            input_schema=input_schema,
            source=ToolSource.MCP,
            internal_name=f"mcp:{server_id}:{original_name}",
            version=version,
        )
        self.register(ToolRegistration(definition, policy, handler))
        return model_name

    def remove_source(self, prefix: str) -> None:
        for name, item in list(self._items.items()):
            if item.definition.internal_name.startswith(prefix):
                self._items.pop(name, None)

    def remove_server(self, server_id: str) -> None:
        self.remove_source(f"mcp:{server_id}:")

    def resolve(self, name: str) -> ToolRegistration | None:
        return self._items.get(name)

    def visible(
        self, context: ToolContext, max_tools: int = 128
    ) -> tuple[ToolDefinition, ...]:
        result: list[ToolDefinition] = []
        for item in self._items.values():
            if not _allowed(item.policy, context):
                continue
            result.append(item.definition)
            if len(result) >= max_tools:
                break
        return tuple(result)

    def snapshot(self, context: ToolContext) -> ToolSnapshot:
        versions = tuple(
            sorted(
                (item.definition.name, item.definition.version)
                for item in self._items.values()
                if _allowed(item.policy, context)
            )
        )
        return ToolSnapshot(
            versions=versions,
            names=frozenset(name for name, _ in versions),
        )

    def validate_arguments(
        self, registration: ToolRegistration, arguments: Mapping[str, Any]
    ) -> str | None:
        validator = Draft202012Validator(registration.definition.input_schema)
        errors = sorted(validator.iter_errors(dict(arguments)), key=str)
        if not errors:
            return None
        return _format_validation_error(errors[0])

    def _validate_schema(self, schema: dict[str, Any]) -> None:
        try:
            encoded = json.dumps(schema, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ToolRegistrationError("工具 Schema 不可序列化") from exc
        if len(encoded) > self.schema_max_bytes:
            raise ToolRegistrationError("工具 Schema 超过大小上限")
        if _depth(schema) > self.schema_max_depth:
            raise ToolRegistrationError("工具 Schema 嵌套过深")
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ToolRegistrationError("工具 Schema 不合法") from exc


def _allowed(policy: ToolPolicy, context: ToolContext) -> bool:
    if not policy.enabled:
        return False
    if context.guild_id is None and not policy.allowed_in_dm:
        return False
    if policy.requires_admin and not context.is_admin:
        return False
    if policy.authority is Authority.CALLER_AUTHORITY and not context.is_admin:
        if not policy.required_permissions:
            return False
        if not all(
            permission in context.guild_permissions
            for permission in policy.required_permissions
        ):
            return False
    return True


def _depth(value: Any, level: int = 0) -> int:
    if level > 256:
        return level
    if isinstance(value, dict):
        return max((_depth(item, level + 1) for item in value.values()), default=level)
    if isinstance(value, list):
        return max((_depth(item, level + 1) for item in value), default=level)
    return level


def _coerce_output(value: Any) -> ToolRunOutput:
    if isinstance(value, dict):
        raw_images = value.get("_tool_images")
        clean = {key: item for key, item in value.items() if key != "_tool_images"}
        images = (
            tuple(item for item in raw_images if isinstance(item, ImagePart))
            if isinstance(raw_images, (list, tuple))
            else ()
        )
        error = clean.get("error")
        return ToolRunOutput(
            content=json.dumps(clean, ensure_ascii=False),
            structured=clean,
            status=(
                ToolStatus.EXECUTION_ERROR if error else ToolStatus.SUCCESS
            ),
            error_code="tool_business_error" if error else None,
            images=images,
        )
    if isinstance(value, str):
        status = (
            ToolStatus.EXECUTION_ERROR
            if value.startswith(("[DiscordTool]Error:", "Error:"))
            else ToolStatus.SUCCESS
        )
        return ToolRunOutput(
            content=value,
            status=status,
            error_code="tool_business_error" if status is not ToolStatus.SUCCESS else None,
        )
    return ToolRunOutput(content=str(value))


def _format_validation_error(error: ValidationError) -> str:
    path = ".".join(str(part) for part in error.path) or "<root>"
    return f"{path}: {error.message}"


def _mcp_alias(
    server_id: str, original_name: str, existing: Mapping[str, ToolRegistration]
) -> str:
    base = f"mcp_{server_id}_{original_name}"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", base)[:56].strip("_") or "mcp_tool"
    if safe not in existing:
        return safe
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
    candidate = f"{safe[:55]}_{digest}"
    if candidate not in existing:
        return candidate
    raise ToolRegistrationError(f"MCP 工具别名冲突: {base}")
