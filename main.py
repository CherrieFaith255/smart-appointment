import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect, select, func, text
from .db import engine, SessionLocal, load_offset, _off
from .models import Base, Patient
from . import seed, ai, services, routes
from .config import DEMO_MODE
from .security import SECRET

SCHEDULER_LOCK_ID = 1043629872
DEFAULT_SECRET = "change-this-to-a-long-random-string"


def tick():
    if engine.dialect.name != "postgresql":
        with SessionLocal() as db:
            services.ensure_all(db)
            services.run_escalation(db)
        return

    with engine.connect() as lock_connection:
        locked = bool(lock_connection.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": SCHEDULER_LOCK_ID},
        ).scalar())
        lock_connection.commit()
        if not locked:
            return
        try:
            with SessionLocal() as db:
                services.ensure_all(db)
                services.run_escalation(db)
        finally:
            try:
                lock_connection.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": SCHEDULER_LOCK_ID},
                )
                lock_connection.commit()
            except Exception:
                lock_connection.invalidate()
                raise


async def scheduler():
    while True:  # checks for due reminders every 20 seconds
        await asyncio.sleep(20)
        try:
            await asyncio.to_thread(tick)
        except Exception as e:
            print("scheduler error:", e)


@asynccontextmanager
async def lifespan(app):
    if not DEMO_MODE and SECRET == DEFAULT_SECRET:
        raise RuntimeError("Set a unique SECRET_KEY before starting outside demo mode.")
    Base.metadata.create_all(engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS active BOOLEAN"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN active SET DEFAULT TRUE"
            ))
            connection.execute(text(
                "UPDATE users SET active = TRUE WHERE active IS NULL"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN active SET NOT NULL"
            ))
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS all_patients BOOLEAN"
            ))
            connection.execute(text(
                "UPDATE users SET all_patients = TRUE WHERE role = 'doctor' AND all_patients IS NULL"
            ))
            connection.execute(text(
                "UPDATE users SET all_patients = TRUE WHERE role != 'doctor' AND all_patients IS NULL"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN all_patients SET DEFAULT TRUE"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN all_patients SET NOT NULL"
            ))
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS specialties TEXT"
            ))
            connection.execute(text(
                "UPDATE users SET specialties = '[]' WHERE specialties IS NULL"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN specialties SET DEFAULT '[]'"
            ))
            connection.execute(text(
                "ALTER TABLE users ALTER COLUMN specialties SET NOT NULL"
            ))
    elif "specialties" not in {column["name"] for column in inspect(engine).get_columns("users")}:
        with engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN specialties TEXT NOT NULL DEFAULT '[]'"
            ))
    with SessionLocal() as db:
        if DEMO_MODE and not db.scalar(select(func.count(Patient.id))):
            seed.run(db)
        if DEMO_MODE:
            seed.ensure_demo_staff(db)
        if DEMO_MODE:
            load_offset(db)
        else:
            _off[0] = 0
        print("AI model:", ai.train(db))
    task = asyncio.create_task(scheduler())
    yield
    task.cancel()


app = FastAPI(title="Butasi Hospital: Smart Appointment and AI Prescription System", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}
app.include_router(routes.router)
app.mount("/", StaticFiles(directory=Path(__file__).parent.parent / "frontend", html=True), name="site")
