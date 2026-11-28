"""Docker Engine API 호출 (docker-gate 경유).

docker-gate 는 허용한 컨테이너의 조회·로그·start/restart 만 통과시킨다 (gate.py 참고).
"""
import struct

import httpx

from config import env


def base_url() -> str:
    return env("DOCKER_API_URL", "http://docker-gate:2375").rstrip("/")


async def container_state(client: httpx.AsyncClient, name: str) -> dict | None:
    """컨테이너 상태. 조회 자체가 실패하면 None(알 수 없음)."""
    try:
        response = await client.get(f"{base_url()}/containers/{name}/json")
    except httpx.HTTPError:
        return None
    if response.status_code == 404:
        return {"exists": False, "running": False, "status": "없음"}
    if response.status_code != 200:
        return None
    data = response.json()
    state = data.get("State", {})
    return {
        "exists": True,
        "running": bool(state.get("Running")),
        "status": state.get("Status", ""),
        "exit_code": state.get("ExitCode"),
        "oom": bool(state.get("OOMKilled")),
        "finished": state.get("FinishedAt", ""),
        "restarts": data.get("RestartCount", 0),
    }


async def container_action(client: httpx.AsyncClient, name: str, action: str) -> bool:
    if action not in {"start", "restart"}:  # 이 모듈은 start/restart 외 동작을 하지 않는다
        raise ValueError(action)
    try:
        response = await client.post(f"{base_url()}/containers/{name}/{action}", timeout=30)
    except httpx.HTTPError:
        return False
    return response.status_code in {204, 304}  # 304: 이미 그 상태


def demux(raw: bytes) -> list[str]:
    """Docker 로그 스트림(8바이트 헤더 + 본문 반복)을 줄 단위로 푼다. TTY 컨테이너면 그대로 해석."""
    lines, pos = [], 0
    while pos + 8 <= len(raw) and raw[pos] in (0, 1, 2) and raw[pos + 1:pos + 4] == b"\x00\x00\x00":
        (size,) = struct.unpack(">I", raw[pos + 4:pos + 8])
        lines.extend(raw[pos + 8:pos + 8 + size].decode(errors="replace").splitlines())
        pos += 8 + size
    if pos == 0:
        lines = raw.decode(errors="replace").splitlines()
    return lines


async def container_logs(client: httpx.AsyncClient, name: str, tail: int) -> list[str] | None:
    try:
        response = await client.get(
            f"{base_url()}/containers/{name}/logs",
            params={"stdout": 1, "stderr": 1, "tail": tail, "timestamps": 1},
        )
    except httpx.HTTPError:
        return None
    return demux(response.content) if response.status_code == 200 else None
