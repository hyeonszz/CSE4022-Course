"""규칙 기반 장애 유형 진단.

유형은 여기서 확정하고, Claude는 그 결과를 '설명'만 한다(원인을 추측하거나 유형을 바꾸지 않는다).
설계(규칙이 진단하고 LLM은 설명, 확신도·근거·확인 못한 것 분리)는 팀 프로젝트 SlotLock의 AIOps를 따랐다.
다만 컨테이너 상태를 cAdvisor 이름 정규식 대신 Docker API에서 직접 읽는다.
"""
from dataclasses import asdict, dataclass, field

from config import LABELS

MIN_REQUESTS = 20  # 오류율·지연으로 "서비스 저하"를 판단하기 위한 최근 5분 최소 요청 수

PROBE_TEXT = {
    "ok": "/health 응답 정상",
    "http_error": "/health 가 5xx 응답 (앱은 응답하지만 DB 질의 실패)",
    "read_timeout": "/health 연결은 됐지만 응답이 없음(타임아웃)",
    "connect_timeout": "/health 연결 자체가 타임아웃",
    "connect_error": "/health 연결 실패(거부)",
    "error": "/health 호출 중 알 수 없는 오류",
    "skipped": "/health 탐침 미설정",
}


@dataclass
class Diagnosis:
    kind: str
    title: str
    confidence: str  # 높음 / 중간 / 낮음
    facts: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _stopped_fact(role: str, state: dict) -> str:
    label = LABELS[role]
    if not state.get("exists"):
        return f"{label} 컨테이너가 존재하지 않음"
    parts = [f"종료 코드 {state.get('exit_code')}"]
    parts.append("메모리 부족(OOM)으로 종료됨" if state.get("oom") else "OOM 종료는 아님")
    if state.get("finished"):
        parts.append(f"종료 시각 {state['finished'][:19]}Z")
    return f"{label} 컨테이너 중지됨 ({', '.join(parts)})"


def classify(containers: dict[str, dict | None], probe: dict, metrics: dict[str, float | None]) -> Diagnosis:
    status = probe.get("status", "skipped")
    probe_fact = PROBE_TEXT.get(status, status)
    missing: list[str] = []
    if all(state is None for state in containers.values()):
        return Diagnosis(
            "docker_unreachable", "컨테이너 상태를 조회하지 못함", "낮음",
            facts=[probe_fact], missing=["모든 컨테이너 상태(Docker API 접근 불가)"],
            checks=["aiops → docker-gate 연결과 docker-gate 컨테이너 상태 확인"],
        )
    unknown = [LABELS[role] for role, state in containers.items() if state is None]
    if unknown:
        missing.append("상태를 알 수 없는 컨테이너: " + ", ".join(unknown))

    def running(role: str) -> bool | None:
        state = containers.get(role)
        return None if state is None else state["running"]

    facts = [probe_fact]
    requests, errors = metrics.get("requests_5m") or 0, metrics.get("errors_5m") or 0
    p95 = metrics.get("p95_seconds")
    if requests:
        facts.append(f"최근 5분 요청 {requests:.0f}건, 5xx {errors:.0f}건")
    if p95 is not None:
        facts.append(f"p95 지연 {p95 * 1000:.0f}ms")

    # 1) DB 컨테이너 중지: 앱은 살아 있어도 모든 요청이 503이 된다 (가장 흔한 의존성 장애)
    if running("db") is False:
        app_part = "앱 컨테이너는 실행 중" if running("app") else "앱도 함께 중지됨"
        return Diagnosis(
            "dependency_down", "DB 컨테이너 중지로 인한 서비스 장애", "높음",
            facts=facts + [_stopped_fact("db", containers["db"]), app_part],
            missing=missing + ["DB가 중지된 근본 원인은 컨테이너 상태만으로 확정할 수 없음"],
            checks=[
                "docker logs --tail 100 <DB 컨테이너> 로 종료 직전 로그 확인",
                "DB 기동 후 /health 와 데이터(할 일 목록)가 그대로인지 확인",
                "볼륨(postgres-data)은 삭제하지 말 것",
            ],
        )

    # 2) 앱 컨테이너 중지
    if running("app") is False:
        return Diagnosis(
            "process_down", "앱 컨테이너가 중지됨", "높음",
            facts=facts + [_stopped_fact("app", containers["app"])],
            missing=missing + ["중지 원인(로그 확인 필요)"],
            checks=["docker logs --tail 200 <앱 컨테이너> 에서 종료 직전 에러 확인", "최근 배포·환경변수 변경 확인"],
        )

    # 3) 앱은 실행 중인데 /health 응답이 없음
    if status == "read_timeout":
        return Diagnosis(
            "hang", "앱 먹통 (프로세스는 살아 있으나 응답 없음)", "중간",
            facts=facts + ["앱 컨테이너는 실행 중"],
            missing=missing + ["먹통 원인(데드락, DB 풀 고갈 등은 로그 필요)"],
            checks=["앱 로그에서 마지막 요청과 에러 확인", "DB 연결 수 확인", "계속 응답이 없으면 앱 재시작"],
        )
    if status in {"connect_error", "connect_timeout", "error"}:
        return Diagnosis(
            "network_path", "앱은 실행 중인데 /health 접속 실패 (네트워크 경로 문제 의심)", "낮음",
            facts=facts + ["앱 컨테이너는 실행 중"], missing=missing,
            checks=["compose 네트워크와 포트 매핑 확인", "앱 컨테이너 안에서 curl localhost:8000/health"],
        )

    # 4) DB 컨테이너는 실행 중인데 앱이 질의에 실패
    if status == "http_error" or metrics.get("pg_up") == 0:
        extra = ["postgres-exporter 기준 pg_up = 0 (DB 접속 불가)"] if metrics.get("pg_up") == 0 else []
        return Diagnosis(
            "db_unreachable", "DB 컨테이너는 실행 중이나 접속·질의에 실패", "중간",
            facts=facts + ["DB 컨테이너는 실행 중"] + extra,
            missing=missing + ["접속 실패 원인(인증, 연결 한도, 복구 중 등)"],
            checks=["docker logs --tail 100 <DB 컨테이너> 확인", "DB 연결 수(max_connections)와 비밀번호 설정 확인"],
        )

    # 5) exporter 중지 (서비스 장애는 아니지만 모니터링이 눈을 잃는다)
    stopped = [LABELS[role] for role in ("db_exporter", "cadvisor", "node_exporter") if running(role) is False]
    if stopped:
        return Diagnosis(
            "exporter_down", f"{', '.join(stopped)} 중지 (서비스는 정상)", "높음",
            facts=facts + [f"{name} 컨테이너 실행 중이 아님" for name in stopped], missing=missing,
            checks=["중지된 exporter 종료 코드와 로그 확인", "Prometheus Targets 화면에서 수집 상태 확인"],
        )

    # 6) 모두 실행 중인데 오류율·지연이 높음
    # 요청이 적으면 p95·오류율이 한두 건에 크게 흔들려 오진하므로, 표본이 20건 이상일 때만 판단한다
    if requests >= MIN_REQUESTS and (errors / requests >= 0.05 or (p95 is not None and p95 >= 0.5)):
        return Diagnosis(
            "service_degraded", "서비스는 살아 있으나 오류율 또는 지연이 높음", "낮음",
            facts=facts, missing=missing + ["오류·지연의 원인(로그, 느린 엔드포인트 분석)"],
            checks=["엔드포인트별 5xx·지연 대시보드 확인", "앱 로그 확인"],
        )

    return Diagnosis(
        "healthy", "현재 이상 없음 (일시적이었거나 이미 복구됨)", "중간",
        facts=facts, missing=missing, checks=["알림 발생 시각 전후 대시보드 확인"],
    )
