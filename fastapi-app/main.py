import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from prometheus_fastapi_instrumentator import Instrumentator  # 추가
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Date, String, create_engine, delete, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
APP_VERSION = "10.0.0"

# DB 접속 정보는 환경변수로 주입 (compose/Jenkins가 PostgreSQL 주소를 넘김). 없으면 로컬 SQLite 파일 사용
DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{BASE_DIR / 'todo.db'}")
engine = create_engine(DATABASE_URL, pool_pre_ping=True)  # pool_pre_ping: 끊어진 연결을 자동 감지
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Todo(Base):
    __tablename__ = "todos"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(String(500), default="")
    completed: Mapped[bool] = mapped_column(default=False)
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(engine)  # 테이블이 없으면 생성 (있으면 그대로 둠)
    yield


app = FastAPI(title="Todo List", version=APP_VERSION, lifespan=lifespan)


def get_db():
    with SessionLocal() as db:
        yield db


@app.exception_handler(SQLAlchemyError)
async def db_error_handler(request: Request, exc: SQLAlchemyError):
    custom_logger.error("DB error on %s %s: %s", request.method, request.url.path, exc.__class__.__name__)
    return JSONResponse(status_code=503, content={"detail": "데이터베이스에 연결할 수 없습니다."})


# Prometheus 메트릭 엔드포인트(/metrics): 요청 수·응답 시간 등을 자동 수집
Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

# 액세스 로그를 stdout으로 기록: Docker가 컨테이너 로그로 저장하고 Alloy가 읽어 Loki로 전송
custom_logger = logging.getLogger("custom.access")
custom_logger.setLevel(logging.INFO)
custom_logger.addHandler(logging.StreamHandler(sys.stdout))
custom_logger.propagate = False  # 상위 로거로 넘겨 두 번 찍히는 것을 방지

# uvicorn 기본 액세스 로그는 끄고 아래 미들웨어가 대신 기록 (요청당 2줄 방지)
logging.getLogger("uvicorn.access").disabled = True


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start
    client = request.client.host if request.client else "-"
    # 형식: IP - "METHOD PATH HTTP/1.1" 상태코드 응답시간 (Grafana LogQL pattern이 이 형식으로 파싱)
    custom_logger.info(
        f'{client} - "{request.method} {request.url.path} HTTP/1.1" '
        f'{response.status_code} {duration:.3f}s'
    )
    return response


class TodoIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=500)
    completed: bool = False
    priority: Literal["high", "normal", "low"] = "normal"
    due_date: date | None = None  # 마감일 (YYYY-MM-DD), 없으면 null


class TodoItem(TodoIn):
    model_config = ConfigDict(from_attributes=True)  # SQLAlchemy 객체를 그대로 응답 모델로 변환
    id: int


DB_ERROR_RESPONSE = {503: {"description": "데이터베이스에 연결할 수 없는 경우"}}
NOT_FOUND_RESPONSE = {404: {"description": "해당 id의 할 일을 찾을 수 없는 경우"}}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"version": APP_VERSION})


@app.get("/health", responses=DB_ERROR_RESPONSE)
def health(db: Session = Depends(get_db)):
    # 앱이 살아 있는지 + DB에 실제로 질의할 수 있는지 확인 (AIOps가 "앱 장애"와 "DB 장애"를 구분하는 데 사용)
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/todos", response_model=list[TodoItem], responses=DB_ERROR_RESPONSE)
def list_todos(db: Session = Depends(get_db)):
    return db.scalars(select(Todo).order_by(Todo.id)).all()


@app.post(
    "/todos",
    response_model=TodoItem,
    status_code=status.HTTP_201_CREATED,
    responses=DB_ERROR_RESPONSE,
)
def create_todo(todo: TodoIn, db: Session = Depends(get_db)):
    new_todo = Todo(**todo.model_dump())
    db.add(new_todo)
    db.commit()
    return new_todo


@app.put(
    "/todos/{todo_id}",
    response_model=TodoItem,
    responses={**NOT_FOUND_RESPONSE, **DB_ERROR_RESPONSE},
)
def update_todo(todo_id: int, todo: TodoIn, db: Session = Depends(get_db)):
    item = db.get(Todo, todo_id)
    if item is None:
        raise HTTPException(status_code=404, detail="할 일을 찾을 수 없습니다.")
    for field, value in todo.model_dump().items():
        setattr(item, field, value)
    db.commit()
    return item


@app.patch("/todos/complete-all", responses=DB_ERROR_RESPONSE)
def complete_all_todos(db: Session = Depends(get_db)):
    result = db.execute(update(Todo).where(Todo.completed.is_(False)).values(completed=True))
    db.commit()
    return {"updated": result.rowcount}


@app.delete("/todos/completed", responses=DB_ERROR_RESPONSE)
def delete_completed_todos(db: Session = Depends(get_db)):
    result = db.execute(delete(Todo).where(Todo.completed.is_(True)))
    db.commit()
    return {"deleted": result.rowcount}


@app.delete(
    "/todos/{todo_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**NOT_FOUND_RESPONSE, **DB_ERROR_RESPONSE},
)
def delete_todo(todo_id: int, db: Session = Depends(get_db)):
    item = db.get(Todo, todo_id)
    if item is None:
        raise HTTPException(status_code=404, detail="할 일을 찾을 수 없습니다.")
    db.delete(item)
    db.commit()
