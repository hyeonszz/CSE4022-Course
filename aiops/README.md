# AIOps: 장애 감지 → 진단 → Claude 분석 → 자동 복구

To-Do 서비스(FastAPI + PostgreSQL)에 적용한 AIOps 파이프라인이다.
구조와 설계 원칙(규칙이 진단하고 LLM은 설명만 한다, 허용 목록 기반 자동 복구, 확신도·쿨다운·dry-run 기본값)은 팀 프로젝트 SlotLock의 `monitoring/aiops`를 참고했고, 이 프로젝트의 구성(컨테이너 상태를 Docker API로 직접 확인, docker-gate, Grafana 알림 코드화)에 맞게 다시 작성했다.

```text
DB 컨테이너 중지
  └ Grafana 알림 규칙(todo-db-down: pg_up < 1, 20초 지속)
      └ POST aiops:8088/webhook (Bearer 토큰)
          ├ 컨테이너 상태(Docker API) + /health 탐침 + Prometheus 지표 수집
          ├ 규칙으로 장애 유형 확정 (dependency_down, 확신도 높음)
          ├ Discord 1차 알림: 진단 + 복구 계획
          ├ 자동 복구: docker-gate 경유 `start postgres` → 컨테이너 실행 + /health 200 확인
          └ Discord 2차 알림: 복구 결과 + Claude 근본 원인 후보 설명
```

## 구성

| 파일 | 역할 |
|---|---|
| `diagnose.py` | 규칙 기반 장애 유형 진단 (근거·확인 못한 것·확신도를 분리) |
| `remediate.py` | 진단 유형 → 허용된 복구 동작 선택, 쿨다운(30분 2회), 실행 후 검증 |
| `webhook.py` | Grafana 웹훅 수신, Claude 분석, Discord 전송 |
| `gate.py` | Docker 소켓을 가진 유일한 서비스. 허용한 컨테이너의 조회·로그·start/restart만 통과 |
| `docker_api.py` | aiops → docker-gate 호출 |
| `redact.py` | Claude·Discord로 보내기 전에 비밀번호·토큰·IP 등을 가림 |
| `../grafana/provisioning/` | 알림 규칙 2개, 웹훅 수신자, 데이터소스를 코드로 정의 |

## 진단과 자동 복구

| 진단 유형 | 의미 | 자동 복구 |
|---|---|---|
| `dependency_down` | DB 컨테이너 중지 | DB 기동 (**`SELF_HEAL_ALLOW_DEPENDENCIES=true`일 때만**, 볼륨은 유지) |
| `process_down` | 앱 컨테이너 중지 | 앱 기동 |
| `hang` | 앱은 실행 중인데 `/health` 무응답 | 앱 재시작 |
| `exporter_down` | exporter 중지 (서비스는 정상) | exporter 기동 |
| `db_unreachable`, `service_degraded`, `network_path` 등 | 원인 불명 또는 위험 | 하지 않음 (사람이 판단) |

- 복구는 **진단 유형에서만** 선택한다. 알림 문구, 로그, Claude 응답은 명령을 만들 수 없다.
- 기본값은 **dry-run**(`SELF_HEAL_ENABLED=false`)이다. 실제 복구는 `SELF_HEAL_ENABLED=true`, `SELF_HEAL_DRY_RUN=false`가 모두 필요하다.
- 같은 복구는 30분에 2회로 제한하고, 확신도가 `낮음`이면 실행하지 않는다.
- Claude 호출이나 Discord 전송이 실패해도 진단과 복구는 그대로 진행된다.

## 권한 최소화 (docker-gate)

자동 복구에는 컨테이너를 start/restart할 권한이 필요하다. Docker 소켓은 사실상 서버 root 권한이라, 소켓을 `aiops`에 주지 않고 `docker-gate`만 갖게 했다.
`docker-gate`는 4가지 요청(`GET json`, `GET logs`, `POST start`, `POST restart`)과 이 프로젝트의 컨테이너 이름만 허용한다. 생성·삭제·exec·이미지·볼륨은 라우트 자체가 없다(테스트로 확인).
처음에는 `docker-socket-proxy`를 썼지만, 쓰기를 허용하려면 `POST=1`이 필요하고 그러면 컨테이너 생성까지 열려서 직접 만들었다.

## 설정 (`.env`, Git에 올리지 않음)

| 이름 | 설명 |
|---|---|
| `AIOPS_WEBHOOK_TOKEN` | (필수) Grafana → aiops 인증 토큰. 없으면 모든 요청을 거부 |
| `DISCORD_WEBHOOK_URL` | 알림을 받을 Discord 웹훅. 없으면 aiops 로그(`docker logs aiops`)에만 남김 |
| `ANTHROPIC_API_KEY` | Claude 분석용. 없으면 규칙 진단만 전달 |
| `ANTHROPIC_MODEL` | 기본 `claude-haiku-5-5` |
| `SELF_HEAL_ENABLED` / `SELF_HEAL_DRY_RUN` | 실제 복구 여부 (기본 false / true) |
| `SELF_HEAL_ALLOW_DEPENDENCIES` | DB 자동 기동 허용 (기본 false) |

## 직접 확인하는 방법

```bash
docker compose up -d --build            # 서버에서
docker stop postgres                    # DB 장애 주입
docker logs -f aiops                    # 진단·복구 보고서 (Discord 미설정 시)
curl -s -H "Authorization: Bearer $AIOPS_WEBHOOK_TOKEN" http://localhost:8088/last   # 마지막 결과
docker ps --filter name=postgres        # 자동으로 다시 떠 있는지
```

앱 장애는 `docker stop FastApi-app`(컨테이너 이름은 `CONTAINER_NAME`)으로 주입한다. 알림은 약 30~90초 안에 온다(Grafana 평가 10초 주기 + 지속 20초 + 전송 대기 5초).

## 테스트

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q               # 진단 규칙, 복구 계획·실행, gate 차단, 가리기 (36개)
```

## 한계

- DB 컨테이너가 **왜** 멈췄는지는 종료 코드와 OOM 여부까지만 확인한다. 원인은 Claude의 "후보" 설명과 사람의 확인이 필요하다.
- 서버 전체가 꺼지면 같은 서버의 Grafana·aiops도 함께 멈춰서 알림이 가지 않는다.
- 자동 롤백(직전 이미지로 되돌리기)은 팀 프로젝트에만 있고, 이 프로젝트에는 적용하지 않았다.
- DB 로그는 Docker API로 조회하며 Loki에는 수집되지 않는다(앱 로그만 수집).
