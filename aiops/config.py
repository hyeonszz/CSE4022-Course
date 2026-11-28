"""AIOps가 다루는 컨테이너 이름과 외부 주소. 모두 환경변수로 바꿀 수 있다.

알림·로그·LLM 응답에서 온 문자열은 컨테이너 이름으로 쓰지 않는다. 조작 대상은 여기 정의된 이름뿐이다.
"""
import os


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def flag(name: str, default: bool = False) -> bool:
    return env(name, str(default)).lower() in {"1", "true", "yes", "on"}


def containers() -> dict[str, str]:
    """역할(role) -> 컨테이너 이름."""
    return {
        "app": env("APP_CONTAINER", "FastApi-app"),
        "db": env("DB_CONTAINER", "postgres"),
        "db_exporter": env("DB_EXPORTER_CONTAINER", "postgres-exporter"),
        "cadvisor": env("CADVISOR_CONTAINER", "cadvisor"),
        "node_exporter": env("NODE_EXPORTER_CONTAINER", "node-exporter"),
    }


LABELS = {
    "app": "앱(FastAPI)",
    "db": "DB(PostgreSQL)",
    "db_exporter": "postgres-exporter",
    "cadvisor": "cAdvisor",
    "node_exporter": "node-exporter",
}
