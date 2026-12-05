# CI/CD: main에 합쳐지면 Jenkins가 자동 배포

```text
GitHub main 에 새 커밋(머지)
  └ Jenkins 가 2분마다 레포를 확인해 변경을 감지 (pollSCM)
      ├ 테스트: 앱 pytest, AIOps pytest   (하나라도 실패하면 배포하지 않음)
      ├ 배포:   docker compose up -d --build  (같은 프로젝트 이름으로 기존 컨테이너·볼륨을 이어서 갱신)
      ├ 상태 확인: 앱 컨테이너 안에서 /health 호출 (DB 질의까지 확인)
      └ Discord 알림: 성공 또는 실패
```

파이프라인은 레포 루트의 `Jenkinsfile`에 있고, 서버 주소·계정·비밀번호는 들어 있지 않습니다. 비밀값은 Jenkins Credentials로만 넣습니다.

## 왜 웹훅이 아니라 2분 확인(폴링)인가
GitHub 웹훅은 GitHub 서버가 Jenkins로 요청을 보내는 방식인데, 이 Jenkins는 교내망 안에 있어서 밖(GitHub)에서 접속되지 않습니다(밖에서 8080 포트가 막혀 있음). 폴링은 Jenkins가 밖으로 GitHub를 확인하는 방식이라 막히지 않습니다. 머지 후 최대 약 2분 안에 배포가 시작됩니다.
Jenkins에 외부 주소(예: ngrok)가 생기면 GitHub 웹훅으로 바꿀 수 있습니다.

## Jenkins 설정 (한 번만)

### 1. Credentials 4개 만들기
Jenkins 관리 → Credentials → System → Global → Add Credentials. 종류는 모두 `Secret text`입니다.

| ID (정확히 이 이름) | 값 |
|---|---|
| `todo-postgres-password` | 서버 `.env`의 `POSTGRES_PASSWORD`와 **똑같은 값** |
| `todo-aiops-token` | 서버 `.env`의 `AIOPS_WEBHOOK_TOKEN` (아무 긴 문자열) |
| `todo-discord-webhook` | Discord 웹훅 주소 |
| `todo-anthropic-key` | Anthropic API 키 |

> **`todo-postgres-password`가 서버의 기존 DB 비밀번호와 다르면** 앱이 DB에 접속하지 못해 재시작을 반복합니다. 이미 만들어진 DB 볼륨은 처음 비밀번호를 그대로 기억하기 때문입니다. 반드시 같은 값으로 넣으세요.

### 2. 파이프라인 Job 만들기
New Item → 이름 `todo-cicd` → **Pipeline** → OK, 그다음:

- Pipeline → Definition: **Pipeline script from SCM**
- SCM: **Git**, Repository URL: `https://github.com/hyeonszz/CSE4022-Course.git`
- Branch Specifier: `*/main`
- Script Path: `Jenkinsfile`
- Save

### 3. 첫 빌드를 직접 한 번 실행
Build Now를 한 번 누릅니다. 이후부터는 `Jenkinsfile`의 `pollSCM`이 켜져서 새 커밋이 있으면 자동 실행됩니다. (화면에서 Build Triggers → Poll SCM에 `H/2 * * * *`을 직접 넣어도 같습니다.)

## 동작 방식과 주의점
- **같은 프로젝트 이름:** `COMPOSE_PROJECT_NAME=cse4022-course`로 서버에 이미 떠 있는 스택과 같은 이름을 씁니다. 그래서 같은 컨테이너와 볼륨(DB 데이터 포함)을 이어서 갱신합니다.
- **첫 배포 때 잠깐 재생성:** Jenkins 작업 폴더 기준으로 설정 파일 경로가 바뀌어서, 처음 한 번은 Prometheus·Grafana 등이 재생성됩니다(볼륨은 유지). 잠깐 접속이 끊길 수 있습니다.
- **배포 대상:** `sonarqube`, `jmeter`는 제외합니다. SonarQube는 데이터가 쌓이는 별도 스택입니다.
- **직접 배포와 섞지 않기:** Jenkins와 서버에서 `docker compose up`을 동시에 하면 충돌합니다. 자동 배포를 켠 뒤에는 서버에서 직접 실행하지 마세요.
- **동시 실행 방지:** 배포가 겹치지 않도록 한 번에 하나만 실행합니다.
- **AIOps 설정:** 자동 복구 설정(`SELF_HEAL_*`)은 `Jenkinsfile`의 `environment`에서 켜져 있습니다.
- **Docker 권한:** Jenkins를 실행하는 계정이 `docker` 명령을 쓸 수 있어야 합니다. 이전 주차에서 Docker 배포가 되었다면 이미 갖춰져 있습니다.

## 확인하는 방법
1. 레포에 작은 변경을 머지(push)합니다.
2. 약 2분 안에 Jenkins에서 `todo-cicd` 빌드가 자동으로 시작되는지 봅니다.
3. 빌드가 초록색(성공)이면 Discord에 "To-Do 배포 성공"이 옵니다.
4. 테스트가 실패하도록 일부러 코드를 깨뜨리면 배포 단계로 가지 않고 "배포 실패" 알림이 옵니다.

## 이 구성에 없는 것 (한계)
- **PR 단계 검사:** PR이 열릴 때의 테스트는 돌지 않습니다. 합쳐진 뒤(main)에만 실행됩니다. PR마다 검사하려면 Multibranch Pipeline과 GitHub 접근 토큰이 필요합니다.
- **자동 롤백:** 배포가 실패하면 알림만 가고 이전 버전으로 되돌리지는 않습니다. 앱 장애는 AIOps가 감지해 복구를 시도합니다.
- **통합 테스트:** 배포 후 API 테스트(`tests_integration`)는 포함하지 않았습니다. 상태 확인은 `/health`로 합니다.

## 운영 기록
- 2026-12-06 Jenkins `todo-cicd` 첫 수동 빌드 성공. 이후 main에 새 커밋이 생기면 자동 시작되는지 확인함
