"""Sample hospital data: registry with phone numbers, 14 days of dose history, today's mixed bookings, staff accounts.
Edit the 'Test Patient' row to use your own name and phone (format 2567XXXXXXXX), then run:  python -m backend.seed --reset"""
import random, sys
from datetime import datetime, timedelta, time
from sqlalchemy import select
from .db import engine, SessionLocal, now, set_offset, offset_for
from .models import *
from .security import hash_pw
from . import services as S

REG = [  # name, phone, age, visits, medicines (name, times per day), how forgetful (0 to 1)
    ("Nakato Grace", "256700100201", 34, 3, [("Amoxicillin 500mg", 3)], 0.15),
    ("Okello John", "256700100202", 67, 5, [("Metformin 500mg", 2), ("Amlodipine 5mg", 1)], 0.55),
    ("Mugisha David", "256700100203", 41, 2, [("Artemether-Lumefantrine", 2)], 0.08),
    ("Namono Sarah", "256700100204", 12, 4, [("Cotrimoxazole 480mg", 2)], 0.40),
    ("Atim Joy", "256700100205", 29, 1, [("Ferrous sulphate 200mg", 1)], 0.20),
    ("Test Patient (edit me)", "256700000000", 30, 2, [("Metformin 500mg", 2)], 0.35),
]
WALK = ["Akello Mary", "Tumusiime Paul", "Nansubuga Esther", "Odongo Brian", "Achieng Lydia", "Byaruhanga Tom", "Nalwoga Hope", "Kizza Moses", "Auma Patience",
        "Lubega Henry", "Namutebe Joan", "Opio Samuel", "Birungi Alice", "Wasswa Dennis", "Apio Christine", "Mukasa Robert", "Kiiza Joseph", "Nambozo Rose", "Ssali Ronald"]
MEDS = ["Metformin 500mg", "Amlodipine 5mg", "Amoxicillin 500mg", "Losartan 50mg", "Atorvastatin 20mg", "Cotrimoxazole 480mg", "Paracetamol 500mg", "Enalapril 5mg", "Omeprazole 20mg", "Salbutamol inhaler"]
HR = [9, 9, 10, 9, 10, 10, 9, 11, 10, 9, 10, 11, 9, 10, 10, 9, 11, 10, 9, 10, 11, 8, 12, 14]


def history(db, rng, p, rx, forget):
    streak, today = 0, now().date()
    for back in range(14, 0, -1):
        day = today - timedelta(days=back)
        for t in S.TIMES[rx.times_per_day]:
            h = int(t[:2])
            pm = 0.04 + forget * 0.5 * (1.6 if h >= 17 else 1.0 if h >= 12 else 0.6) + (0.12 if p.age > 60 or p.age < 16 else 0) + min(streak, 3) * 0.08
            miss = rng.random() < min(pm, 0.85)
            at = datetime.combine(day, datetime.strptime(t, "%H:%M").time())
            db.add(Dose(patient_id=p.id, rx_id=rx.id, medicine=rx.medicine, scheduled_at=at, status="missed" if miss else "taken",
                        recorded_at=None if miss else at + timedelta(minutes=rng.randint(0, 40)), r1=True, r2=miss))
            streak = streak + 1 if miss else 0


def run(db, reset=False):
    rng = random.Random(42)
    set_offset(db, offset_for(7, 30))  # demo clock starts at 07:30 today
    for u, role in (("doctor", "doctor"), ("reception", "reception"), ("admin", "admin")):
        db.add(User(role=role, username=u, pw_hash=hash_pw("butasi123"), all_patients=(role == "doctor")))
    people = [(n, ph, a, v, m, f) for n, ph, a, v, m, f in REG]
    for i, n in enumerate(WALK):
        chronic = i < 10
        people.append((n, f"2567001003{i:02d}", rng.randint(18, 75), rng.randint(1, 4) if chronic else 0,
                       [(MEDS[i % 10], rng.randint(1, 3))] if chronic else [], rng.random() * 0.7))
    pats = []
    for n, ph, a, v, meds, f in people:
        p = Patient(mrn="TMP" + ph, name=n, phone=ph, age=a, visits=v)
        db.add(p)
        db.flush()
        p.mrn = f"BH-{p.id:04d}"
        pats.append(p)
        for med, k in meds:
            rx = Prescription(patient_id=p.id, medicine=med, times_per_day=k, start_date=now().date() - timedelta(days=14), duration_days=60, generated_until=now().date() - timedelta(days=1))
            db.add(rx)
            db.flush()
            history(db, rng, p, rx, f)
            S.ensure_doses(db, rx, now().date() + timedelta(days=2))
    names = [p for p in pats if p.name != "Test Patient (edit me)"]
    for i, p in enumerate(names[:5] + names[6:]):  # today's mixed bookings, crowded between 09:00 and 11:00
        kind = "FU" if p.visits > 0 else "NEW"
        if i >= 5:
            kind = "NEW" if (i * 7) % 5 < 2 else "FU"
            p.visits = 0 if kind == "NEW" else max(p.visits, 1)
        db.add(Appointment(patient_id=p.id, kind=kind, date=now().date(), hour=HR[i], minute=(i * 10) % 60, status="in" if i == 0 else "wait"))
    db.commit()


def ensure_demo_staff(db):
    """Ensure demo staff accounts exist in databases created before admin support."""
    for username, role in (("doctor", "doctor"), ("reception", "reception"), ("admin", "admin")):
        account = db.scalar(select(User).where(User.username == username))
        if account:
            account.role = role
            account.active = True
        else:
            db.add(User(
                role=role,
                username=username,
                pw_hash=hash_pw("butasi123"),
                active=True,
                all_patients=True,
            ))
    db.commit()


if __name__ == "__main__":
    from .models import Base
    if "--reset" in sys.argv:
        Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.scalar(select(Patient.id)):
            sys.exit('The database already has data. Use --reset to start again.')
        run(db)
    print("Sample data loaded. Demo staff logins: doctor / butasi123, reception / butasi123, admin / butasi123")
