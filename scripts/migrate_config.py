#!/usr/bin/env python3
"""Offline config migration for future -> finalize after the prefix-prompt rename.
Target schema: CHAT_PREFIX_PROMPT_FILE / CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE.
Legacy CUSTOM_PROMPT_1 / CUSTOM_PROMPT_2 remain migration input names only.
Run from the NEW repository with its dependencies installed. No service I/O.

Usage:
    python scripts/migrate_config.py --source <old repo> --output <new dir>
"""
from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path
import re
import sys
import tempfile

# Explicit mapping of canonical environment keys to the new typed settings.
# Defaults come from load_config, never from .env.example or a duplicate table.
SECTIONS = {
    'bot': 'DISCORD_TOKEN:token TARGET_GUILD_IDS:target_guild_ids ADMIN_IDS:admin_ids ALLOWED_CHANNELS:allowed_channels',
    'track': '''EMBED_TITLE:embed_title EMBED_TEXT:embed_text EMBED_ERROR:embed_error
        UPDATE_TITLE:update_title UPDATE_TEXT:update_text UPDATE_ERROR:update_error
        DM_PANEL_TITLE:dm_panel_title DM_PANEL_TEXT:dm_panel_text VIEW_UPDATES_TITLE:view_updates_title
        VIEW_UPDATES_TEXT:view_updates_text MANAGE_SUBS_TITLE:manage_subs_title MANAGE_AUTHORS_TITLE:manage_authors_title
        TRACK_NEW_THREAD_EMBED_TITLE:new_thread_embed_title TRACK_NEW_THREAD_EMBED_TEXT:new_thread_embed_text
        UPDATE_MENTION_MAX_NUMBER:mention_max UPDATE_MENTION_DELAY:mention_delay_ms UPDATES_PER_PAGE:updates_per_page
        TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS:new_thread_from_allowed_channels TRACK_NEW_THREAD_QUEUE_SIZE:new_thread_queue_size''',
    'database': 'MYSQL_HOST:host MYSQL_PORT:port MYSQL_USER:user MYSQL_PASSWORD:password MYSQL_DATABASE:database POOL_SIZE:pool_size',
    'llm': '''LLM_FORMAT:format BASE_URL:base_url MODEL:model LLM_ENDPOINT:endpoint LLM_STREAM:stream
        TOOL_CALL_MODE:tool_call_mode GEMINI_SEARCH:gemini_search LLM_API_KEY:api_key
        ADDITIONAL_HEADER:additional_header BODY_ARGUMENT:body_argument LLM_ALLOW_CHANNELS:allow_channels''',
    'chat': '''LLM_CHAT_SETUP:enabled CHAT_PROMPT_FILE:prompt_file CUSTOM_TOOL_PROMPT_FILE:custom_tool_prompt_file
        CHAT_PREFIX_PROMPT_FILE:prefix_prompt_file CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE:tool_retry_prefix_prompt_file IMG_VIEW:image_view
        CHAT_HISTORY_LIMIT:history_limit CHAT_HISTORY_TIMEOUT:history_timeout CHAT_MAX_TOOL_ROUNDS:max_tool_rounds
        ENABLE_CUSTOM_TOOLS:enable_custom_tools SEARXNG_URL:searxng_url''',
    'summary': 'SUMMARY_SETUP:enabled SUMMARY_PROMPT_FILE:prompt_file SUMMARY_HISTORY_MAX:history_max SUMMARY_HISTORY_TIMEOUT:history_timeout UTC_ZONE:utc_zone',
    'lottery': '''LOTTERY_SETUP:enabled LOTTERY_DEFAULT_ROLE_ID:default_role_id LOTTERY_PREVIEW_LIMIT:preview_limit
        LOTTERY_PREVIEW_TTL:preview_ttl LOTTERY_DRAW_ATTEMPTS:draw_attempts LOTTERY_DRAW_CONCURRENCY:draw_concurrency
        LOTTERY_DRAW_TIMEOUT:draw_timeout LOTTERY_DELIVERY_ATTEMPTS:delivery_attempts LOTTERY_DELIVERY_CONCURRENCY:delivery_concurrency
        LOTTERY_DELIVERY_SEND_TIMEOUT:delivery_send_timeout LOTTERY_RETRY_INITIAL:retry_initial LOTTERY_RETRY_MAX:retry_max
        LOTTERY_QUERY_BATCH:query_batch LOTTERY_IDLE_INTERVAL:idle_interval''',
    'mcp': '''MCP_ENABLED:enabled MCP_CONFIG_FILE:config_file MCP_MAX_SERVERS:max_servers MCP_MAX_TOOLS_PER_SERVER:max_tools_per_server
        MCP_SERVER_CONCURRENCY:server_concurrency MCP_RESPONSE_MAX_BYTES:response_max_bytes MCP_BACKOFF_INITIAL:backoff_initial
        MCP_BACKOFF_MAX:backoff_max MCP_DISCOVERY_INTERVAL:discovery_interval MCP_CONNECT_TIMEOUT:connect_timeout MCP_CALL_TIMEOUT:call_timeout''',
    'logging': '''LOG_LEVEL:level LOG_FORMAT:format LOG_STDOUT_ENABLED:stdout_enabled LOG_FILE_ENABLED:file_enabled
        LOG_FILE_PATH:file_path LOG_FILE_MAX_MIB:file_max_mib LOG_BACKUP_COUNT:backup_count LOG_QUEUE_CAPACITY:queue_capacity
        LOG_CRITICAL_QUEUE_CAPACITY:critical_queue_capacity LOG_RECORD_MAX_BYTES:record_max_bytes LOG_FLUSH_TIMEOUT:flush_timeout
        LOG_AGGREGATION_INTERVAL:aggregation_interval LOG_AGGREGATION_MAX_KEYS:aggregation_max_keys''',
    'scheduler': '''HISTORY_MAX_INFLIGHT:history_max_inflight HISTORY_MAX_PER_USER:history_max_per_user HISTORY_MAX_PER_CHANNEL:history_max_per_channel
        HISTORY_WORKERS:history_workers HISTORY_PAGE_SIZE:history_page_size HISTORY_CHANNEL_RATE:channel_rate HISTORY_CHANNEL_WINDOW:channel_window
        HISTORY_PAGE_ATTEMPTS:page_attempts HISTORY_TOTAL_EXTRA_RETRIES:total_extra_retries HISTORY_BACKOFF_INITIAL:backoff_initial
        HISTORY_BACKOFF_MAX:backoff_max HISTORY_PAGE_TIMEOUT:page_timeout HISTORY_ETA_SAMPLE_COUNT:eta_samples CHECKPOINT_TTL:checkpoint_ttl
        CHECKPOINT_MAX_ITEMS:checkpoint_max_items CHECKPOINT_MAX_MESSAGES:checkpoint_max_messages HISTORY_GLOBAL_HELD_MESSAGES:global_held_messages''',
    'media': '''MEDIA_MAX_IMAGE_BYTES:max_image_bytes MEDIA_MAX_AGENT_BYTES:max_agent_bytes MEDIA_CACHE_BYTES:cache_bytes
        MEDIA_CACHE_ITEMS:cache_items MEDIA_TTL:ttl MEDIA_CONCURRENCY:concurrency MEDIA_TIMEOUT:timeout''',
    'tools': '''TOOL_GLOBAL_CONCURRENCY:global_concurrency TOOL_AGENT_CONCURRENCY:agent_concurrency TOOL_TIMEOUT:timeout
        TOOL_ARGUMENT_MAX_BYTES:argument_max_bytes TOOL_TEXT_RESULT_MAX_BYTES:text_result_max_bytes TOOL_SCHEMA_MAX_BYTES:schema_max_bytes
        TOOL_SCHEMA_MAX_DEPTH:schema_max_depth TOOL_PENDING_TASKS:pending_tasks''',
    'agent': '''AGENT_MAX_GLOBAL:max_global_agents AGENT_MAX_PER_USER:max_user_agents AGENT_MAX_TOOL_ROUNDS:max_tool_rounds
        AGENT_MAX_TOOL_CALLS:max_tool_calls AGENT_REQUEST_TIMEOUT:request_timeout AGENT_TOTAL_TIMEOUT:total_timeout
        AGENT_ATTEMPTS:attempts AGENT_EXTRA_RETRIES:extra_retries AGENT_MAX_VISIBLE_TOOLS:max_visible_tools''',
}
KEY_MAP = {key: (section, field) for section, entries in SECTIONS.items()
           for entry in entries.split() for key, field in [entry.split(':')]}
ALIASES = {'BOT_TOKEN', 'TARGET_GUILD_ID', 'GEMINI_TOOL_CALL'}
PROMPTS = {
    'SYSTEM_PROMPT': 'CHAT_PROMPT_FILE', 'CUSTOM_PROMPT_1': 'CHAT_PREFIX_PROMPT_FILE',
    'CUSTOM_PROMPT_2': 'CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE', 'CUSTOM_TOOL_PROMPT': 'CUSTOM_TOOL_PROMPT_FILE',
}


class MigrationError(Exception):
    pass


def serialize(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, (tuple, frozenset, set)):
        return ','.join(map(str, sorted(value)))
    return str(value)


def read_env(path):
    from dotenv.parser import parse_stream
    result = {}
    with path.open(encoding='utf-8-sig') as handle:
        for binding in parse_stream(handle):
            if binding.error:
                raise MigrationError(f'.env syntax error at line {binding.original.line}')
            if binding.key is None:
                continue
            if binding.key in result:
                raise MigrationError(f'duplicate environment key: {binding.key}')
            if binding.value is None:
                raise MigrationError(f'environment key without value: {binding.key}')
            if '${' in binding.value:
                raise MigrationError(f'interpolation requires manual resolution: {binding.key}')
            result[binding.key] = binding.value
    return result


def safe_value(node, values):
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, bool, type(None))):
        return node.value
    if isinstance(node, ast.Name) and node.id in values:
        return values[node.id]
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        for part in node.values:
            if not isinstance(part, ast.Constant) or not isinstance(part.value, str):
                raise ValueError('dynamic expression')
            pieces.append(part.value)
        return ''.join(pieces)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = safe_value(node.left, values), safe_value(node.right, values)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
    raise ValueError('dynamic expression')


def read_python(path, wanted):
    values = {}
    unresolved = set()
    # Never import or execute legacy Python. Only top-level simple assignments.
    tree = ast.parse(path.read_text(encoding='utf-8-sig'), filename=path.name)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
            expr = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
            expr = stmt.value
        else:
            # A conditional/loop/function assignment to a migrated name is not safe to infer.
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in wanted:
                    unresolved.add(n.id)
            continue
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            try:
                values[target.id] = safe_value(expr, values)
            except ValueError:
                values.pop(target.id, None)
                if target.id in wanted:
                    unresolved.add(target.id)
    bad = unresolved & set(wanted)
    if bad:
        raise MigrationError(f'{path.name}: dynamic fields need manual migration: {", ".join(sorted(bad))}')
    return {key: values[key] for key in wanted if key in values}


def parse_mapping(raw, key, parser):
    for line in raw.splitlines():
        if line.strip() and (not line.strip().startswith('-') or ':' not in line):
            raise MigrationError(f'{key}: unsupported line; manual migration required')
    try:
        return parser(raw)
    except Exception:
        raise MigrationError(f'{key}: invalid scalar mapping') from None


def render_mapping(data, parser, key):
    text = '\n'.join(f' - {k} : {str(v).lower() if isinstance(v, bool) else v}' for k, v in data.items())
    if parser(text) != data:
        raise MigrationError(f'{key}: scalar serialization is not lossless')
    return text


def set_equivalent(env, key, value):
    if key in env and env[key] != value:
        raise MigrationError(f'conflicting values for {key}; resolve manually')
    env[key] = value


def migrate_values(old, parser):
    env = dict(old)
    notes = []
    if 'BOT_TOKEN' in env:
        set_equivalent(env, 'DISCORD_TOKEN', env.pop('BOT_TOKEN'))
        notes.append('BOT_TOKEN -> DISCORD_TOKEN')
    if 'TARGET_GUILD_ID' in env:
        old_ids = env.pop('TARGET_GUILD_ID')
        if 'TARGET_GUILD_IDS' in env:
            ids = set(old_ids.split(',')) | set(env['TARGET_GUILD_IDS'].split(','))
            old_ids = ','.join(sorted({i.strip() for i in ids if i.strip()}))
        env['TARGET_GUILD_IDS'] = old_ids
        notes.append('TARGET_GUILD_ID -> TARGET_GUILD_IDS')
    if 'GEMINI_TOOL_CALL' in env:
        mode = env.pop('GEMINI_TOOL_CALL').strip().lower()
        if mode not in {'gemini', 'custom'}:
            raise MigrationError('unsupported GEMINI_TOOL_CALL')
        set_equivalent(env, 'TOOL_CALL_MODE', 'native' if mode == 'gemini' else 'custom')
        notes.append('GEMINI_TOOL_CALL -> TOOL_CALL_MODE')
    fmt = env.get('LLM_FORMAT', 'openai').lower()
    if env.get('BASE_URL'):
        base = env['BASE_URL']
        # Old LLM always appended this suffix unless # was provided.
        endpoint = base.rstrip('#') if base.endswith('#') else base.rstrip('/') + '/v1/chat/completions'
        set_equivalent(env, 'LLM_ENDPOINT', endpoint)
        if base.endswith('#'):
            env['BASE_URL'] = ''
        notes.append('BASE_URL -> explicit legacy request endpoint')
    if env.get('MODEL', '').endswith('#'):
        env['MODEL'] = env['MODEL'].rstrip('#')
        notes.append('MODEL: removed legacy # suffix')
    body = parse_mapping(env.get('BODY_ARGUMENT', ''), 'BODY_ARGUMENT', parser)
    if 'stream' in body:
        stream = body.pop('stream')
        if not isinstance(stream, bool):
            raise MigrationError('BODY_ARGUMENT.stream must be boolean')
        # Old LLM forced streaming off. Preserve explicit false; true needs review.
        if stream:
            raise MigrationError('old stream=true requires explicit review of new streaming semantics')
        set_equivalent(env, 'LLM_STREAM', '0')
        notes.append('BODY_ARGUMENT.stream -> LLM_STREAM')
    env['BODY_ARGUMENT'] = render_mapping(body, parser, 'BODY_ARGUMENT')
    headers = parse_mapping(env.get('ADDITIONAL_HEADER', ''), 'ADDITIONAL_HEADER', parser)
    if len({k.lower() for k in headers}) != len(headers):
        raise MigrationError('ADDITIONAL_HEADER: duplicate case-insensitive keys')
    for key in list(headers):
        if fmt == 'openai' and key.lower() == 'authorization':
            match = re.fullmatch(r'Bearer (\S+)', str(headers[key]), flags=re.IGNORECASE)
            if match:
                if not env.get('LLM_API_KEY'):
                    env['LLM_API_KEY'] = match.group(1)
                elif env['LLM_API_KEY'] != match.group(1):
                    raise MigrationError('conflicting LLM_API_KEY and Authorization')
                del headers[key]
                notes.append('Authorization Bearer -> LLM_API_KEY (value redacted)')
        if key.lower() == 'content-type' and str(headers[key]) == 'application/json':
            del headers[key]
            notes.append('Content-Type supplied automatically by provider')
    env['ADDITIONAL_HEADER'] = render_mapping(headers, parser, 'ADDITIONAL_HEADER')
    # Old database.py hardcoded port=3306, independent of the host mapping.
    if 'MYSQL_PORT' in env and env['MYSQL_PORT'] != '3306':
        notes.append('MYSQL_PORT: old host mapping replaced by actual Bot connection port 3306')
    env['MYSQL_PORT'] = '3306'
    return env, notes


def dotenv_text(env):
    # Single-quoted values preserve real newlines and # in URLs.
    # Reject ambiguous interpolation; round-trip verified below with the actual parser.
    lines = ['# Migrated config; contains private values. Do not commit.']
    for section, entries in SECTIONS.items():
        lines.append(f'\n# --- {section} ---')
        for entry in entries.split():
            key = entry.split(':')[0]
            if key in env:
                val = env[key]
                if '${' in val or '\x00' in val:
                    raise MigrationError(f'unsupported literal in {key}')
                escaped = val.replace('\\', '\\\\').replace("'", "\\'")
                lines.append(f"{key}='{escaped}'")
    if 'MYSQL_ROOT_PASSWORD' in env:
        val = env['MYSQL_ROOT_PASSWORD']
        if '${' in val or '\x00' in val:
            raise MigrationError('unsupported literal in MYSQL_ROOT_PASSWORD')
        escaped = val.replace('\\', '\\\\').replace("'", "\\'")
        lines.append(f"\n# MySQL container only (current compose shares .env)\nMYSQL_ROOT_PASSWORD='{escaped}'")
    return '\n'.join(lines) + '\n'


def write_private(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8', newline='') as handle:
        handle.write(text)


def run(args):
    source, output, repo = args.source.resolve(), args.output.resolve(), args.repo.resolve()
    if output.exists():
        raise MigrationError('output already exists; refusing overwrite')
    if not (repo / 'src/config.py').is_file():
        raise MigrationError('--repo must point to the NEW repository')
    sys.path.insert(0, str(repo))
    from src.config import _KNOWN_KEYS, load_config
    from src.llm.types import parse_scalar_mapping
    # MYSQL_ROOT_PASSWORD 与 MYSQL_HOST_PORT 属于 Compose 部署配置，
    # 不写入应用迁移输出。
    compose_only = {'MYSQL_ROOT_PASSWORD', 'MYSQL_HOST_PORT'}
    expected = set(_KNOWN_KEYS) - ALIASES - compose_only
    if expected != set(KEY_MAP):
        if {'CHAT_CUSTOM_1_FILE', 'CHAT_CUSTOM_2_FILE'} & expected:
            raise MigrationError('target repository still uses CHAT_CUSTOM_1_FILE / CHAT_CUSTOM_2_FILE; apply prefix-prompt rename first')
        raise MigrationError('new configuration schema differs from this script; review key mapping before migration')
    old = read_env(source / '.env')
    unknown = set(old) - set(_KNOWN_KEYS)
    if unknown:
        raise MigrationError('unknown old keys require review: ' + ', '.join(sorted(unknown)))
    env, notes = migrate_values(old, parse_scalar_mapping)
    defaults = load_config(env={}, runtime_file=None, require_secrets=False)
    # Validate target default paths too; never silently emit legacy filenames.
    if (defaults.chat.prefix_prompt_file != 'config/chat_prefix_prompt.txt'
            or defaults.chat.tool_retry_prefix_prompt_file != 'config/chat_tool_retry_prefix_prompt.txt'):
        raise MigrationError('target prefix prompt defaults differ from agreed filenames')
    defaulted = []
    prompts = {}
    # Python files are optional in env-only mode; never replace actual prompts with examples.
    chat_path = source / 'src/chat/chat_env.py'
    summary_path = source / 'src/summary/summary_env.py'
    if not args.env_only:
        if chat_path.is_file():
            chat = read_python(chat_path, set(PROMPTS) | {'ENABLE_CUSTOM_TOOLS', 'SEARXNG_URL'})
            for key in ('ENABLE_CUSTOM_TOOLS', 'SEARXNG_URL'):
                if key in chat:
                    set_equivalent(env, key, serialize(chat[key]))
                    notes.append(f'chat_env.py:{key} -> {key}')
            for name, key in PROMPTS.items():
                if name in chat:
                    if not isinstance(chat[name], str):
                        raise MigrationError(f'chat_env.py:{name} is not text')
                    prompts[key] = chat[name]
                    notes.append(f'chat_env.py:{name} -> {key}')
        if summary_path.is_file():
            summary = read_python(summary_path, {'SYSTEM_PROMPT'})
            if 'SYSTEM_PROMPT' in summary:
                if not isinstance(summary['SYSTEM_PROMPT'], str):
                    raise MigrationError('summary_env.py:SYSTEM_PROMPT is not text')
                prompts['SUMMARY_PROMPT_FILE'] = summary['SYSTEM_PROMPT']
    for key, (section, field) in KEY_MAP.items():
        if key not in env:
            env[key] = serialize(getattr(getattr(defaults, section), field))
            defaulted.append(key)
    # Check known config values, then actual adapter-protected fields without network.
    cfg = load_config(env=env, runtime_file=None, require_secrets=False)
    if cfg.chat.enabled or cfg.summary.enabled or cfg.lottery.enabled:
        from src.llm.providers.openai import OpenAIProvider
        from src.llm.providers.anthropic import AnthropicProvider
        from src.llm.providers.gemini import GeminiProvider
        from src.llm.types import LLMRequest
        provider = {'openai': OpenAIProvider, 'anthropic': AnthropicProvider, 'gemini': GeminiProvider}[cfg.llm.format](cfg.llm, None)
        protected = set(provider.base_body) & provider.protected_body_keys
        if protected:
            raise MigrationError('BODY_ARGUMENT incompatible keys: ' + ', '.join(sorted(protected)))
        try:
            provider._headers(LLMRequest(messages=()), stream=cfg.llm.stream)
        except Exception:
            raise MigrationError('ADDITIONAL_HEADER conflicts with provider-generated headers') from None
    if not args.env_only:
        required = set()
        if cfg.chat.enabled:
            required.add('CHAT_PROMPT_FILE')
            if cfg.llm.tool_call_mode == 'custom':
                required.update({'CHAT_PREFIX_PROMPT_FILE', 'CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE', 'CUSTOM_TOOL_PROMPT_FILE'})
        if cfg.summary.enabled:
            required.add('SUMMARY_PROMPT_FILE')
        if required - set(prompts):
            raise MigrationError('missing private prompts: ' + ', '.join(sorted(required - set(prompts))) + '; use --env-only only for a partial migration')
        if cfg.mcp.enabled:
            raise MigrationError('existing MCP configuration needs separate migration')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.config-migration-', dir=output.parent) as temp:
        stage = Path(temp) / 'output'
        stage.mkdir(mode=0o700)
        write_private(stage / '.env', dotenv_text(env))
        if read_env(stage / '.env') != env:
            raise MigrationError('dotenv round-trip changed configuration; refusing output')
        if not args.env_only:
            for key, prompt in prompts.items():
                relative = Path(env[key])
                if relative.is_absolute() or '..' in relative.parts or not relative.parts or relative.parts[0] != 'config':
                    raise MigrationError(f'unsafe prompt destination: {key}')
                write_private(stage / relative, prompt)
                notes.append(f'private prompt migrated: {key}')
        write_private(stage / 'config/runtime.env', '# Optional runtime overrides. Explicit empty values clear lists.\n')
        if not args.env_only:
            # Validate paths relative to the generated project layout.
            cwd = Path.cwd()
            try:
                os.chdir(stage)
                load_config(env=env, runtime_file='config/runtime.env', require_secrets=True)
            finally:
                os.chdir(cwd)
        report = ['# Migration report', '', 'Values intentionally omitted.', '',
                  'Validation: ' + ('partial (private prompt files not migrated)' if args.env_only else 'offline config loader passed'),
                  '', 'Conversions:', *['- ' + x for x in notes], '', 'Defaulted keys:', *['- ' + x for x in sorted(defaulted)], '',
                  'Review: production app reads .env; the database container only receives MySQL initialization values. This tool does not change Compose or database data.',
                  'Review: old file logging is replaced by the new configured default unless explicitly set; Docker log retention requires deployment configuration.',
                  'Review: dev Compose publishes MySQL with MYSQL_HOST_PORT; MYSQL_PORT remains the application target port.',
                  'No real service validation was performed.']
        write_private(stage / 'migration-report.md', '\n'.join(report) + '\n')
        if output.exists():
            raise MigrationError('output appeared during migration; refusing overwrite')
        stage.rename(output)
    print(f'Migration completed: {len(defaulted)} defaults, {len(notes)} conversions. Values not printed.')
    if args.env_only:
        print('PARTIAL: private prompts still require migration and validation.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, required=True, help='old repository directory containing .env')
    p.add_argument('--output', type=Path, required=True, help='new output directory; must not exist')
    p.add_argument('--repo', type=Path, default=Path.cwd(), help='new repository directory (default cwd)')
    p.add_argument('--env-only', action='store_true', help='migrate only .env; leave private prompt migration incomplete')
    try:
        run(p.parse_args())
    except MigrationError as exc:
        print(f'Migration stopped: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        # Avoid exposing passwords, prompt text or raw parser errors.
        print(f'Migration stopped ({type(exc).__name__}); inspect configuration locally.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
