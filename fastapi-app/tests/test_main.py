import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import main
from main import Base, Todo, app, get_db

client = TestClient(app)
TestSession = None


@pytest.fixture(autouse=True)
def use_temp_db():
    # 실제 DB 대신 테스트마다 새 인메모리 SQLite 사용 (운영 데이터 보호 + 테스트 간 격리)
    global TestSession
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        with TestSession() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    yield
    app.dependency_overrides.clear()
    engine.dispose()


def write_todos(items: list[dict]) -> None:
    with TestSession() as db:
        db.add_all(Todo(**item) for item in items)
        db.commit()


def read_todos() -> list[dict]:
    with TestSession() as db:
        return [
            {"id": t.id, "title": t.title, "description": t.description, "completed": t.completed,
             "priority": t.priority, "due_date": t.due_date}
            for t in db.scalars(select(Todo).order_by(Todo.id))
        ]


def test_home_page():
    response = client.get("/")
    assert response.status_code == 200


def test_get_todos_empty():
    response = client.get("/todos")
    assert response.status_code == 200
    assert response.json() == []


def test_get_todos_with_items():
    todo = {"id": 1, "title": "Test", "description": "Test description", "completed": False}
    write_todos([todo])
    response = client.get("/todos")
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["title"] == "Test"


def test_create_todo():
    todo = {"title": "Test", "description": "Test description", "completed": False}  # id 는 보내지 않음
    response = client.post("/todos", json=todo)
    assert response.status_code == 201            # 생성 성공 = 201 Created
    assert response.json()["title"] == "Test"
    assert response.json()["id"] == 1             # id 는 서버가 부여
    assert len(read_todos()) == 1                  # DB에도 저장됐는지 확인


def test_create_todo_invalid():
    todo = {"description": "Test description"}    # 필수 필드 title 누락
    response = client.post("/todos", json=todo)
    assert response.status_code == 422


def test_update_todo():
    todo = {"id": 1, "title": "Test", "description": "Test description", "completed": False}
    write_todos([todo])
    updated_todo = {"title": "Updated", "description": "Updated description", "completed": True}
    response = client.put("/todos/1", json=updated_todo)
    assert response.status_code == 200
    assert response.json()["title"] == "Updated"


def test_update_todo_not_found():
    updated_todo = {"title": "Updated", "description": "Updated description", "completed": True}
    response = client.put("/todos/1", json=updated_todo)
    assert response.status_code == 404


def test_delete_todo():
    todo = {"id": 1, "title": "Test", "description": "Test description", "completed": False}
    write_todos([todo])
    response = client.delete("/todos/1")
    assert response.status_code == 204             # 삭제 성공 = 204 No Content (응답 본문 없음)
    assert read_todos() == []


def test_delete_todo_not_found():
    response = client.delete("/todos/1")
    assert response.status_code == 404


def test_delete_completed_todos():
    done = {"id": 1, "title": "Done", "description": "", "completed": True}
    active = {"id": 2, "title": "Active", "description": "", "completed": False}
    write_todos([done, active])
    response = client.delete("/todos/completed")
    assert response.status_code == 200
    assert response.json() == {"deleted": 1}
    remaining = read_todos()
    assert len(remaining) == 1
    assert remaining[0]["title"] == "Active"


def test_delete_completed_todos_none_completed():
    active = {"id": 1, "title": "Active", "description": "", "completed": False}
    write_todos([active])
    response = client.delete("/todos/completed")
    assert response.status_code == 200
    assert response.json() == {"deleted": 0}
    assert len(read_todos()) == 1


def test_complete_all_todos():
    done = {"id": 1, "title": "Done", "description": "", "completed": True}
    active = {"id": 2, "title": "Active", "description": "", "completed": False}
    write_todos([done, active])
    response = client.patch("/todos/complete-all")
    assert response.status_code == 200
    assert response.json() == {"updated": 1}
    assert all(item["completed"] for item in read_todos())


def test_complete_all_todos_already_done():
    done = {"id": 1, "title": "Done", "description": "", "completed": True}
    write_todos([done])
    response = client.patch("/todos/complete-all")
    assert response.status_code == 200
    assert response.json() == {"updated": 0}


def test_create_todo_default_priority():
    response = client.post("/todos", json={"title": "Test"})
    assert response.status_code == 201
    assert response.json()["priority"] == "normal"


def test_create_todo_with_priority():
    response = client.post("/todos", json={"title": "Test", "priority": "high"})
    assert response.status_code == 201
    assert response.json()["priority"] == "high"
    assert read_todos()[0]["priority"] == "high"


def test_create_todo_invalid_priority():
    response = client.post("/todos", json={"title": "Test", "priority": "urgent"})
    assert response.status_code == 422


def test_update_todo_priority():
    client.post("/todos", json={"title": "Test"})
    response = client.put("/todos/1", json={"title": "Test", "priority": "low"})
    assert response.status_code == 200
    assert response.json()["priority"] == "low"


def test_get_todos_without_priority_defaults_to_normal():
    write_todos([{"id": 1, "title": "옛 데이터", "completed": False}])    # priority 를 지정하지 않으면 DB 기본값 적용
    response = client.get("/todos")
    assert response.json()[0]["priority"] == "normal"



def test_due_date_roundtrip():
    created = client.post("/todos", json={"title": "과제", "due_date": "2026-11-17"}).json()
    assert created["due_date"] == "2026-11-17"
    assert client.get("/todos").json()[0]["due_date"] == "2026-11-17"
    updated = client.put(f"/todos/{created['id']}", json={"title": "과제", "due_date": None}).json()
    assert updated["due_date"] is None


def test_due_date_invalid_rejected():
    assert client.post("/todos", json={"title": "x", "due_date": "내일"}).status_code == 422


def test_due_date_missing_in_old_data():
    write_todos([{"id": 1, "title": "old", "description": "", "completed": False}])
    assert client.get("/todos").json()[0]["due_date"] is None


def test_data_persists_across_sessions():
    # 요청이 끝나 세션이 닫혀도 DB 에 남아 있어야 한다 (파일/메모리 방식과의 차이)
    client.post("/todos", json={"title": "persist"})
    assert [t["title"] for t in read_todos()] == ["persist"]


def test_db_failure_returns_503():
    def broken_db():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = broken_db
    response = TestClient(app).get("/todos")
    assert response.status_code == 503


def test_health_ok():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_reports_db_failure():
    def broken_db():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = broken_db
    assert TestClient(app).get("/health").status_code == 503
