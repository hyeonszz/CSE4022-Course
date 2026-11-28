import asyncio
import json
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import docker_api  # noqa: E402
import remediate  # noqa: E402
from diagnose import classify  # noqa: E402
from redact import redact  # noqa: E402

UP = {"exists": True, "running": True, "exit_code": 0, "oom": False, "finished": ""}
DOWN = {"exists": True, "running": False, "exit_code": 137, "oom": False, "finished": "2026-11-28T08:00:00.123Z"}
ALL_UP = {role: UP for role in ("app", "db", "db_exporter", "cadvisor", "node_exporter")}
OK = {"status": "ok"}


def containers(**override):
    return {**ALL_UP, **override}


# ── 진단 ─────────────────────────────────────────────

def test_db_stopped_is_dependency_down():
    diagnosis = classify(containers(db=DOWN), {"status": "http_error"}, {})
    assert diagnosis.kind == "dependency_down"
    assert diagnosis.confidence == "높음"
    assert any("종료 코드 137" in fact for fact in diagnosis.facts)


def test_db_oom_is_reported_as_fact():
    diagnosis = classify(containers(db={**DOWN, "oom": True}), {"status": "http_error"}, {})
    assert any("OOM" in fact and "메모리 부족" in fact for fact in diagnosis.facts)


def test_app_stopped_is_process_down():
    assert classify(containers(app=DOWN), {"status": "connect_error"}, {}).kind == "process_down"


def test_db_down_takes_priority_over_app_down():
    assert classify(containers(app=DOWN, db=DOWN), {"status": "connect_error"}, {}).kind == "dependency_down"


def test_running_app_with_read_timeout_is_hang():
    diagnosis = classify(ALL_UP, {"status": "read_timeout"}, {})
    assert diagnosis.kind == "hang" and diagnosis.confidence == "중간"


def test_db_running_but_health_503_is_db_unreachable():
    assert classify(ALL_UP, {"status": "http_error"}, {}).kind == "db_unreachable"


def test_exporter_down_is_not_a_service_outage():
    assert classify(containers(cadvisor=DOWN), OK, {}).kind == "exporter_down"


def test_high_error_rate_is_degraded_with_low_confidence():
    diagnosis = classify(ALL_UP, OK, {"requests_5m": 100, "errors_5m": 20})
    assert (diagnosis.kind, diagnosis.confidence) == ("service_degraded", "낮음")


def test_few_requests_do_not_trigger_degraded_diagnosis():
    # 요청 10건뿐이면 p95 가 1초로 나와도 표본이 적어 "서비스 저하"로 진단하지 않는다
    diagnosis = classify(ALL_UP, OK, {"requests_5m": 10, "errors_5m": 0, "p95_seconds": 1.0})
    assert diagnosis.kind == "healthy"


def test_everything_normal_is_healthy():
    assert classify(ALL_UP, OK, {"requests_5m": 100, "errors_5m": 0, "p95_seconds": 0.05}).kind == "healthy"


def test_unknown_container_state_is_listed_as_missing_not_guessed():
    diagnosis = classify(containers(db=None), OK, {})
    assert diagnosis.kind == "healthy"
    assert any("상태를 알 수 없는 컨테이너" in item for item in diagnosis.missing)


def test_no_docker_access_is_reported():
    diagnosis = classify({role: None for role in ALL_UP}, OK, {})
    assert diagnosis.kind == "docker_unreachable"


# ── 복구 계획 ─────────────────────────────────────────

def diagnosis_of(kind, confidence="높음"):
    return SimpleNamespace(kind=kind, confidence=confidence)


def test_process_down_plans_app_start(monkeypatch):
    plan = remediate.choose(diagnosis_of("process_down"))
    assert (plan.status, plan.action, plan.targets) == ("planned", "start", ["FastApi-app"])


def test_db_restart_is_opt_in(monkeypatch):
    monkeypatch.delenv("SELF_HEAL_ALLOW_DEPENDENCIES", raising=False)
    assert remediate.choose(diagnosis_of("dependency_down")).status == "skipped"
    monkeypatch.setenv("SELF_HEAL_ALLOW_DEPENDENCIES", "true")
    plan = remediate.choose(diagnosis_of("dependency_down"))
    assert (plan.status, plan.action, plan.targets) == ("planned", "start", ["postgres"])


def test_low_confidence_and_unknown_kinds_are_never_remediated():
    assert remediate.choose(diagnosis_of("hang", "낮음")).status == "skipped"
    for kind in ("service_degraded", "db_unreachable", "healthy", "docker_unreachable"):
        assert remediate.choose(diagnosis_of(kind)).status == "skipped"


def test_target_names_come_only_from_configuration(monkeypatch):
    monkeypatch.setenv("DB_CONTAINER", "postgres-verify")
    monkeypatch.setenv("SELF_HEAL_ALLOW_DEPENDENCIES", "true")
    assert remediate.choose(diagnosis_of("dependency_down")).targets == ["postgres-verify"]


def test_cooldown_blocks_after_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("SELF_HEAL_MAX_ATTEMPTS", "2")
    cooldown = remediate.Cooldown(str(tmp_path / "state.json"))
    assert cooldown.allow("k", now=1000)[0]
    assert cooldown.allow("k", now=1001)[0]
    allowed, reason = cooldown.allow("k", now=1002)
    assert not allowed and "상한" in reason
    assert cooldown.allow("k", now=1000 + 1801)[0]  # 쿨다운이 지나면 다시 허용


# ── 복구 실행 (가짜 Docker API) ───────────────────────

class FakeDocker:
    """start 요청을 받으면 컨테이너가 실행 상태가 되는 가짜 Docker + 앱."""

    def __init__(self, db_running=False):
        self.db_running = db_running
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/containers/postgres/start" and request.method == "POST":
            self.db_running = True
            return httpx.Response(204)
        if path == "/containers/postgres/json":
            return httpx.Response(200, json={"State": {"Running": self.db_running, "Status": "running"}})
        if path == "/health":
            return httpx.Response(200 if self.db_running else 503)
        return httpx.Response(404)


def run_execute(monkeypatch, tmp_path, enabled, dry_run, fake):
    monkeypatch.setenv("DOCKER_API_URL", "http://docker")
    monkeypatch.setenv("SELF_HEAL_ENABLED", enabled)
    monkeypatch.setenv("SELF_HEAL_DRY_RUN", dry_run)
    monkeypatch.setenv("SELF_HEAL_ALLOW_DEPENDENCIES", "true")
    monkeypatch.setenv("SELF_HEAL_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(remediate.asyncio, "sleep", lambda _: asyncio.sleep(0))
    diagnosis = diagnosis_of("dependency_down")
    plan = remediate.choose(diagnosis)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as client:
            return await remediate.execute(plan, diagnosis, client, "http://docker/health")

    return asyncio.run(go())


def test_default_is_dry_run_and_touches_nothing(monkeypatch, tmp_path):
    fake = FakeDocker()
    result = run_execute(monkeypatch, tmp_path, "false", "true", fake)
    assert result.status == "dry_run"
    assert not any(method == "POST" for method, _ in fake.calls)


def test_enabled_start_db_and_verify_health(monkeypatch, tmp_path):
    fake = FakeDocker()
    result = run_execute(monkeypatch, tmp_path, "true", "false", fake)
    assert result.status == "executed"
    assert "/health 200" in result.verification
    assert ("POST", "/containers/postgres/start") in fake.calls
    assert [c for c in fake.calls if c[0] == "POST"] == [("POST", "/containers/postgres/start")]  # start 외 동작 없음


def test_docker_api_rejects_actions_other_than_start_restart():
    async def go():
        async with httpx.AsyncClient() as client:
            await docker_api.container_action(client, "postgres", "kill")

    with pytest.raises(ValueError):
        asyncio.run(go())


# ── 보조 기능 ─────────────────────────────────────────

def test_demux_docker_log_stream():
    def frame(text):
        body = text.encode()
        return bytes([1, 0, 0, 0]) + struct.pack(">I", len(body)) + body

    assert docker_api.demux(frame("first\nsecond\n") + frame("third\n")) == ["first", "second", "third"]
    assert docker_api.demux(b"plain tty line\n") == ["plain tty line"]


def test_redact_hides_secrets_before_sending_outside():
    text = (
        "DATABASE_URL=postgresql+psycopg://todo:S3cretPw@postgres:5432/todo "
        "Authorization: Bearer abc.def.ghi key=sk-ant-api03-ABCDEFGHIJKLMNOP "
        "https://discord.com/api/webhooks/123/abcdef from 10.1.2.3"
    )
    cleaned = redact(text)
    for leaked in ("S3cretPw", "abc.def.ghi", "sk-ant-api03", "discord.com/api/webhooks", "10.1.2.3"):
        assert leaked not in cleaned


def test_webhook_requires_bearer_token(monkeypatch):
    import webhook

    monkeypatch.setenv("AIOPS_WEBHOOK_TOKEN", "t0ken")
    assert webhook.authorized("Bearer t0ken")
    assert not webhook.authorized("Bearer wrong")
    assert not webhook.authorized("")
    monkeypatch.delenv("AIOPS_WEBHOOK_TOKEN")
    assert not webhook.authorized("Bearer ")  # 토큰이 설정되지 않으면 모든 요청을 거부


# ── docker-gate (허용한 요청만 통과) ──────────────────

def gate_client(monkeypatch, seen):
    import gate

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(204 if request.method == "POST" else 200, content=b"{}")

    monkeypatch.setattr(gate, "docker", lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://docker"))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.app), base_url="http://gate")


def gate_call(monkeypatch, method, path, **kwargs):
    seen = []

    async def go():
        async with gate_client(monkeypatch, seen) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(go()).status_code, seen


@pytest.mark.parametrize("method,path", [
    ("GET", "/containers/postgres/json"),
    ("GET", "/containers/FastApi-app/logs"),
    ("POST", "/containers/postgres/start"),
    ("POST", "/containers/FastApi-app/restart"),
])
def test_gate_allows_the_four_permitted_requests(monkeypatch, method, path):
    status, seen = gate_call(monkeypatch, method, path)
    assert status in {200, 204} and len(seen) == 1


@pytest.mark.parametrize("method,path", [
    ("POST", "/containers/create"),
    ("DELETE", "/containers/postgres"),
    ("POST", "/containers/postgres/exec"),
    ("POST", "/containers/postgres/kill"),
    ("POST", "/containers/postgres/stop"),
    ("GET", "/images/json"),
    ("GET", "/volumes"),
    ("POST", "/volumes/create"),
])
def test_gate_blocks_everything_else(monkeypatch, method, path):
    status, seen = gate_call(monkeypatch, method, path)
    assert status in {403, 404, 405} and seen == []


def test_gate_rejects_containers_outside_the_project(monkeypatch):
    status, seen = gate_call(monkeypatch, "POST", "/containers/jenkins/start")
    assert status == 403 and seen == []
    status, seen = gate_call(monkeypatch, "GET", "/containers/sonarqube/json")
    assert status == 403 and seen == []


def test_gate_caps_log_tail(monkeypatch):
    status, seen = gate_call(monkeypatch, "GET", "/containers/postgres/logs", params={"tail": 100000})
    assert status == 200 and seen[0][2]["tail"] == "200"


def test_httpx_request_urls_are_not_logged():
    # Discord 웹훅 주소(토큰 포함)가 INFO 로그에 찍히면 안 된다
    import logging

    import webhook  # noqa: F401

    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


# ── 알림 본문 ─────────────────────────────────────────

def test_report_follows_team_template_sections():
    import webhook

    diagnosis = classify(containers(db=DOWN), {"status": "http_error"}, {})
    plan = remediate.Remediation("executed", "start", ["postgres"], "DB 컨테이너 기동", "컨테이너 실행 + /health 200 응답 확인")
    report = webhook.render_report("todo-db-down", diagnosis, plan)
    for expected in ("🚨 To-Do 장애 감지", "**판단**", "**감지 근거**", "**확인하지 못한 항목**",
                     "**자동 복구**", "✅ 복구 완료", "서비스 기동", "`postgres`", "**추가 확인 사항**"):
        assert expected in report
    assert report.index("**판단**") < report.index("**자동 복구**") < report.index("**추가 확인 사항**")


@pytest.mark.parametrize("status,label", [
    ("dry_run", "🧪 모의 실행"), ("skipped", "⏭️ 자동 복구 생략"), ("blocked", "⛔ 자동 복구 차단"), ("failed", "❌ 자동 복구 실패"),
])
def test_report_shows_each_remediation_status(status, label):
    import webhook

    diagnosis = classify(ALL_UP, OK, {})
    assert label in webhook.render_report("x", diagnosis, remediate.Remediation(status))
