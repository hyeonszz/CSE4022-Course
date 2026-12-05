// To-Do 서비스 CI/CD
// main 브랜치에 변경이 합쳐지면: 테스트 → 배포 → 상태 확인 → Discord 알림
//
// 서버 주소, 계정, 비밀번호는 이 파일에 적지 않는다.
// 비밀값은 Jenkins Credentials 로만 주입한다. 설정 방법은 docs/CICD.md 참고.

def notify(String text) {
    // 알림 실패가 배포 결과를 바꾸지 않도록 || true
    withCredentials([string(credentialsId: 'todo-discord-webhook', variable: 'DISCORD_WEBHOOK_URL')]) {
        withEnv(["MESSAGE=${text}"]) {
            sh '''curl -s -o /dev/null -H "Content-Type: application/json" -d "{\\"content\\": \\"$MESSAGE\\"}" "$DISCORD_WEBHOOK_URL" || true'''
        }
    }
}

pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()   // 배포가 겹치면 컨테이너 이름이 충돌하므로 한 번에 하나만
        timeout(time: 20, unit: 'MINUTES')
    }

    triggers {
        // 교내망 안의 Jenkins 에는 GitHub 웹훅이 닿지 않으므로, 2분마다 레포를 확인해 새 커밋이 있으면 실행한다
        pollSCM('H/2 * * * *')
    }

    environment {
        COMPOSE_PROJECT_NAME = 'cse4022-course'   // 서버에 이미 떠 있는 스택과 같은 프로젝트 이름: 같은 컨테이너와 볼륨을 이어서 갱신
        HOST_PORT = '5001'
        SELF_HEAL_ENABLED = 'true'                // AIOps 자동 복구 사용
        SELF_HEAL_DRY_RUN = 'false'
        SELF_HEAL_ALLOW_DEPENDENCIES = 'true'
        // sonarqube, jmeter 는 배포 대상이 아니다 (SonarQube 는 데이터가 쌓이는 별도 스택)
        SERVICES = 'fastapi-app postgres postgres-exporter prometheus grafana node-exporter cadvisor loki alloy influxdb docker-gate aiops'
    }

    stages {
        stage('테스트: 앱') {
            steps {
                // 서버에 Python 이 없어도 되도록 일회용 컨테이너 안에서 실행 (파일은 tar 로 전달)
                sh '''
                    tar -C fastapi-app -c . | docker run --rm -i python:3.13-slim sh -c \
                        "mkdir /app && tar -x -C /app && cd /app && pip install -q -r requirements.txt && python -m pytest -q"
                '''
            }
        }

        stage('테스트: AIOps') {
            steps {
                sh '''
                    tar -C aiops -c . | docker run --rm -i python:3.13-slim sh -c \
                        "mkdir /app && tar -x -C /app && cd /app && pip install -q -r requirements-dev.txt && python -m pytest -q tests"
                '''
            }
        }

        stage('배포') {
            // 여러 브랜치 파이프라인이면 main 만 배포하고, 단일 파이프라인이면 항상 배포한다
            when { expression { env.BRANCH_NAME == null || env.BRANCH_NAME == 'main' } }
            steps {
                withCredentials([
                    string(credentialsId: 'todo-postgres-password', variable: 'POSTGRES_PASSWORD'),
                    string(credentialsId: 'todo-aiops-token', variable: 'AIOPS_WEBHOOK_TOKEN'),
                    string(credentialsId: 'todo-discord-webhook', variable: 'DISCORD_WEBHOOK_URL'),
                    string(credentialsId: 'todo-anthropic-key', variable: 'ANTHROPIC_API_KEY'),
                ]) {
                    sh 'docker compose config -q'
                    sh 'docker compose up -d --build $SERVICES'
                }
            }
        }

        stage('상태 확인') {
            when { expression { env.BRANCH_NAME == null || env.BRANCH_NAME == 'main' } }
            steps {
                // 앱 컨테이너 안에서 /health (DB 질의까지 확인)를 호출한다. Jenkins 의 네트워크 위치와 무관하게 동작한다
                sh '''
                    for i in $(seq 1 30); do
                        if docker exec FastApi-app python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)"; then
                            echo "health check OK"
                            exit 0
                        fi
                        sleep 2
                    done
                    echo "health check FAILED"
                    docker logs --tail 40 FastApi-app || true
                    exit 1
                '''
            }
        }
    }

    post {
        success {
            script { notify("To-Do 배포 성공 #${env.BUILD_NUMBER} (${(env.GIT_COMMIT ?: 'unknown').take(7)})") }
        }
        failure {
            script { notify("To-Do 배포 실패 #${env.BUILD_NUMBER} (${(env.GIT_COMMIT ?: 'unknown').take(7)}) Jenkins 콘솔 로그를 확인하세요") }
        }
    }
}
