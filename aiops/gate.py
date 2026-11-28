"""docker-gate: Docker 소켓을 가진 유일한 서비스. 허용한 요청 4가지만 통과시키는 작은 중계기.

  GET  /containers/{이름}/json      상태 조회
  GET  /containers/{이름}/logs      최근 로그 (줄 수 상한 있음)
  POST /containers/{이름}/start     기동
  POST /containers/{이름}/restart   재시작

{이름}은 config.containers() 에 있는 이 프로젝트의 컨테이너뿐이다. 그 외 경로(생성, 삭제, exec, 이미지, 볼륨 등)는
라우트 자체가 없어 404 가 된다. aiops 서비스가 침해되더라도 할 수 있는 일이 이 범위로 제한된다.
(docker-socket-proxy 는 쓰기를 허용하려면 POST=1 이 필요하고 그러면 컨테이너 생성까지 열려서 직접 만들었다.)
"""
import re

import httpx
from fastapi import FastAPI, HTTPException, Response

from config import containers, env

app = FastAPI(title="docker-gate", docs_url=None, redoc_url=None, openapi_url=None)
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
MAX_TAIL = 200


def docker() -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(uds=env("DOCKER_SOCKET", "/var/run/docker.sock"))
    return httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=30)


def checked(name: str) -> str:
    if not NAME.match(name) or name not in set(containers().values()):
        raise HTTPException(status_code=403, detail="허용되지 않은 컨테이너")
    return name


async def forward(method: str, path: str, **kwargs) -> Response:
    async with docker() as client:
        try:
            upstream = await client.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Docker 소켓에 연결할 수 없음")
    return Response(upstream.content, status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type"))


@app.get("/containers/{name}/json")
async def inspect(name: str):
    return await forward("GET", f"/containers/{checked(name)}/json")


@app.get("/containers/{name}/logs")
async def logs(name: str, tail: int = 30):
    params = {"stdout": 1, "stderr": 1, "timestamps": 1, "tail": max(1, min(tail, MAX_TAIL))}
    return await forward("GET", f"/containers/{checked(name)}/logs", params=params)


@app.post("/containers/{name}/start")
async def start(name: str):
    return await forward("POST", f"/containers/{checked(name)}/start")


@app.post("/containers/{name}/restart")
async def restart(name: str):
    return await forward("POST", f"/containers/{checked(name)}/restart", params={"t": 10})
