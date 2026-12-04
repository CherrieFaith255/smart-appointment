import os
from datetime import datetime, timedelta, date, time
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

load_dotenv()
URL = os.environ.get("DATABASE_URL", "postgresql+psycopg2://butasi:butasi@localhost:5432/butasi")
args = {"check_same_thread": False} if URL.startswith("sqlite") else {}
engine = create_engine(URL, pool_pre_ping=True, connect_args=args)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_db():
    with SessionLocal() as s:
        yield s


# Hospital clock. Normally real time. For demos the offset can be changed so reminders can be shown quickly.
_off = [0]


def now():
    return datetime.now().replace(microsecond=0) + timedelta(minutes=_off[0])


def load_offset(db):
    from .models import Setting
    s = db.get(Setting, "clock_offset")
    _off[0] = int(s.value) if s else 0


def set_offset(db, minutes):
    from .models import Setting
    _off[0] = int(minutes)
    s = db.get(Setting, "clock_offset")
    if s:
        s.value = str(_off[0])
    else:
        db.add(Setting(key="clock_offset", value=str(_off[0])))
    db.commit()


def offset_for(hh, mm):
    target = datetime.combine(date.today(), time(hh, mm))
    return round((target - datetime.now()).total_seconds() / 60)
