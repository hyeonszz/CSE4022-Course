"""결정론적 자동 복구.

알림·로그·LLM 텍스트는 명령을 만들지 않는다. 진단 유형에서 미리 허용한 컨테이너와 동작(start/restart)만 선택한다.
허용 목록·확신도 기준·재시작 횟수 제한(쿨다운)·기본 dry-run 구조는 팀 프로젝트 SlotLock의 remediate.py를 따랐다.
SSH 대신 docker-gate(허용한 컨테이너의 start/restart만 통과)를 통해 Docker API로 실행한다.
"""
import asyncio
import json
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

import docker_api
from config import LABELS, containers, env, flag

# 진단 유형 -> (동작, 대상 역할, 설명)
SAFE_ACTIONS = {
    "process_down": ("start", ["app"], "앱 컨테이너 기동"),
    "hang": ("restart", ["app"], "앱 먹통: 앱 재시작"),
    "exporter_down": ("start", ["db_exporter", "cadvisor", "node_exporter"], "중지된 exporter 기동"),
}
DEPENDENCY_ACTION = ("start", ["db"], "DB 컨테이너 기동 (데이터 볼륨은 그대로 유지)")
CONFIDENCE = {"낮음": 0, "중간": 1, "높음": 2}


@dataclass
class Remediation:
    status: str  # planned / dry_run / executed / failed / blocked / skipped
    action: str | None = None
    targets: list[str] | None = None  # 컨테이너 이름
    reason: str | None = None
    verification: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def choose(diagnosis) -> Remediation:
    """진단 결과만으로 허용된 복구 계획을 만든다."""
    minimum = CONFIDENCE.get(env("SELF_HEAL_MIN_CONFIDENCE", "중간"), 1)
    if CONFIDENCE.get(diagnosis.confidence, 0) < minimum:
        return Remediation("skipped", reason="진단 확신도가 자동 복구 기준보다 낮음")
    selected = SAFE_ACTIONS.get(diagnosis.kind)
    if diagnosis.kind == "dependency_down":
        if not flag("SELF_HEAL_ALLOW_DEPENDENCIES"):
            return Remediation("skipped", reason="DB 자동 기동은 SELF_HEAL_ALLOW_DEPENDENCIES=true 일 때만 허용")
        selected = DEPENDENCY_ACTION
    if not selected:
        return Remediation("skipped", reason="이 장애 유형은 자동 복구 허용 목록에 없음")
    action, roles, reason = selected
    names = containers()
    return Remediation("planned", action, [names[role] for role in roles], reason)


class Cooldown:
    """재시작 루프를 막는 작은 영속 상태 저장소."""

    def __init__(self, path: str | None = None):
        self.path = Path(path or env("SELF_HEAL_STATE_FILE", "/data/self-heal-state.json"))

    def allow(self, key: str, now: float | None = None) -> tuple[bool, str | None]:
        now = now or time.time()
        cooldown = int(env("SELF_HEAL_COOLDOWN_SECONDS", "1800"))
        maximum = int(env("SELF_HEAL_MAX_ATTEMPTS", "2"))
        try:
            values = json.loads(self.path.read_text())
        except (OSError, ValueError):
            values = {}
        attempts = [stamp for stamp in values.get(key, []) if now - stamp < cooldown]
        if len(attempts) >= maximum:
            return False, f"최근 {cooldown // 60}분 내 자동 복구 {len(attempts)}회: 상한 도달"
        attempts.append(now)
        values[key] = attempts
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as handle:
            json.dump(values, handle)
            temporary = handle.name
        Path(temporary).replace(self.path)
        return True, None


async def _wait(check, seconds: int) -> bool:
    for _ in range(seconds):
        if await check():
            return True
        await asyncio.sleep(1)
    return False


async def execute(plan: Remediation, diagnosis, client: httpx.AsyncClient, health_url: str,
                  cooldown: Cooldown | None = None) -> Remediation:
    """계획을 실행하고 결과를 검증한다. 설정이 없으면 항상 dry-run."""
    if plan.status != "planned":
        return plan
    if not flag("SELF_HEAL_ENABLED") or flag("SELF_HEAL_DRY_RUN", True):
        plan.status = "dry_run"
        return plan

    permitted, reason = (cooldown or Cooldown()).allow(f"{diagnosis.kind}:{plan.action}:{','.join(plan.targets)}")
    if not permitted:
        plan.status, plan.reason = "blocked", reason
        return plan

    for name in plan.targets:
        if not await docker_api.container_action(client, name, plan.action):
            plan.status, plan.reason = "failed", f"{name} {plan.action} 요청 실패"
            return plan

    async def all_running() -> bool:
        states = [await docker_api.container_state(client, name) for name in plan.targets]
        return all(state and state["running"] for state in states)

    if not await _wait(all_running, 30):
        plan.status, plan.reason, plan.verification = "failed", "컨테이너가 실행 상태가 되지 않음", "정상화 확인 실패"
        return plan

    names = containers()
    if names["app"] in plan.targets or names["db"] in plan.targets:
        async def healthy() -> bool:
            try:
                return (await client.get(health_url, timeout=3)).status_code == 200
            except httpx.HTTPError:
                return False

        if not await _wait(healthy, 45):
            plan.status, plan.reason, plan.verification = "failed", "기동 후에도 /health 가 정상이 아님", "정상화 확인 실패"
            return plan
        plan.verification = "컨테이너 실행 + /health 200 응답 확인"
    else:
        plan.verification = "컨테이너 실행 상태 확인: " + ", ".join(LABELS[r] for r in ("db_exporter", "cadvisor", "node_exporter") if containers()[r] in plan.targets)
    plan.status = "executed"
    return plan
