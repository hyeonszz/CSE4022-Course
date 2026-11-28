"""todo.json 의 기존 데이터를 DB(DATABASE_URL)로 옮기는 1회성 스크립트.

사용: docker compose exec fastapi-app python migrate_json_to_db.py
이미 데이터가 들어 있는 DB에는 실행하지 않는다(중복 방지).
"""
import json
import sys
from datetime import date
from pathlib import Path

from sqlalchemy import func, select

from main import Base, SessionLocal, Todo, engine

JSON_FILE = Path(__file__).resolve().parent / "todo.json"


def main() -> int:
    if not JSON_FILE.exists():
        print("todo.json 이 없어 옮길 데이터가 없습니다.")
        return 0

    items = json.loads(JSON_FILE.read_text(encoding="utf-8"))
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.scalar(select(func.count()).select_from(Todo)):
            print("DB에 이미 데이터가 있어 중단합니다.")
            return 1
        for item in items:
            due = item.get("due_date")
            db.add(Todo(
                id=item["id"],
                title=item["title"],
                description=item.get("description", ""),
                completed=item.get("completed", False),
                priority=item.get("priority", "normal"),
                due_date=date.fromisoformat(due) if due else None,
            ))
        db.commit()
    print(f"{len(items)}건을 DB로 옮겼습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
