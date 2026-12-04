"""生产部署文件与公开配置示例的静态约束。"""

from __future__ import annotations

from pathlib import Path

from src.config import _KNOWN_KEYS

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_production_dockerfile_installs_locked_dependencies() -> None:
    dockerfile = _read("Dockerfile")
    assert "requirements.lock" in dockerfile
    assert "requirements.txt" not in dockerfile
    assert "USER appuser" in dockerfile


def test_devcontainer_reuses_locked_production_set() -> None:
    dockerfile = _read(".devcontainer/Dockerfile")
    assert "requirements-dev.txt" in dockerfile
    assert "mariadb-connector" not in dockerfile


def test_dockerignore_excludes_secrets_and_local_prompts() -> None:
    lines = {
        line.strip()
        for line in _read(".dockerignore").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert ".env" in lines
    assert "config/*" in lines
    assert "src/chat/chat_env.py" in lines


def test_production_compose_does_not_mount_source() -> None:
    compose = _read("docker-compose.prod.yml")
    assert ".:/workspace" not in compose
    assert "./config:/app/config:ro" in compose
    assert "condition: service_healthy" in compose
    assert "dockerfile: Dockerfile" in compose


def test_env_example_has_no_duplicate_keys() -> None:
    keys: list[str] = []
    for line in _read(".env.example").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        keys.append(text.split("=", 1)[0].strip())
    assert len(keys) == len(set(keys)), "存在重复配置键"


def test_env_example_keys_are_known() -> None:
    unknown: list[str] = []
    for line in _read(".env.example").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key = text.split("=", 1)[0].strip()
        if key not in _KNOWN_KEYS:
            unknown.append(key)
    assert unknown == []



def test_development_compose_uses_mounted_dotenv() -> None:
    compose = _read("docker-compose.yml")
    assert "env_file:" not in compose
    assert ".:/workspace" in compose
    assert "${MYSQL_HOST_PORT:-3307}:3306" in compose


def test_database_containers_receive_only_mysql_settings() -> None:
    for relative in ("docker-compose.yml", "docker-compose.prod.yml"):
        compose = _read(relative)
        db = compose.split("db:", 1)[1]
        assert "env_file" not in db
        assert "DISCORD_TOKEN" not in db
        assert "LLM_API_KEY" not in db
        for key in (
            "MYSQL_DATABASE",
            "MYSQL_USER",
            "MYSQL_PASSWORD",
            "MYSQL_ROOT_PASSWORD",
        ):
            assert key in db


def test_production_app_keeps_explicit_env_file() -> None:
    compose = _read("docker-compose.prod.yml")
    app = compose.split("app:", 1)[1].split("db:", 1)[0]
    assert "env_file:" in app
    assert "- .env" in app


def test_migration_materials_are_not_shipped() -> None:
    assert ".migration/" in _read(".gitignore")
    assert ".migration" in _read(".dockerignore")
