"""Business logic: reminders, escalation, and rule-based appointment scheduling."""
import json
import threading
from datetime import datetime, timedelta, time
from sqlalchemy import select
from sqlalchemy import text
from .db import now
from .models import *
from . import ai

LANE = {"NEW": [8, 9, 10, 11], "FU": [12, 13, 14, 15]}  # first visits in the morning, follow-ups in the afternoon
DUR = {"NEW": 30, "FU": 12}  # predicted consultation minutes
# Capacity assumes one provider and does not allow overlapping consultations.
MINUTES_PER_HOUR = 60
CAP = {kind: MINUTES_PER_HOUR // duration for kind, duration in DUR.items()}
HRS = list(range(8, 16))
TIMES = {1: ["08:00"], 2: ["08:00", "20:00"], 3: ["08:00", "14:00", "20:00"]}
URGENT_SYMPTOMS = {
    "chest pain",
    "trouble breathing",
    "difficulty breathing",
    "shortness of breath",
    "fainting",
    "unconsciousness",
}
hm = lambda d: d.strftime("%H:%M")
BOOKING_LOCK = threading.RLock()


def get_setting(db, k):
    s = db.get(Setting, k)
    return s.value if s else None


def notify(db, p, text):
    """Saves the message for the patient app. A real SMS gateway (e.g. Africa's Talking) would be called here."""
    db.add(Notification(patient_id=p.id, created_at=now(), text=text))
    print(f"[SMS to +{p.phone}] {text}")


def reminder_text(p, d, prob):
    fn = p.name.split()[0]
    if prob > 0.6:
        return f"Butasi Hospital: Hello {fn}, your {d.medicine} is due at {hm(d.scheduled_at)}. This is an early reminder because this time of day is easy to miss. Please confirm once taken."
    return f"Butasi Hospital: {fn}, please take your {d.medicine} at {hm(d.scheduled_at)}."


# ---------- doses ----------
def ensure_doses(db, rx, until):
    d = max(rx.generated_until + timedelta(days=1), rx.start_date)
    end = min(until, rx.start_date + timedelta(days=rx.duration_days - 1))
    n = now()
    while d <= end:
        for t in TIMES[rx.times_per_day]:
            at = datetime.combine(d, datetime.strptime(t, "%H:%M").time())
            if at >= n:
                db.add(Dose(patient_id=rx.patient_id, rx_id=rx.id, medicine=rx.medicine, scheduled_at=at))
        rx.generated_until = d
        d += timedelta(days=1)
    if now().date() > rx.start_date + timedelta(days=rx.duration_days - 1):
        rx.active = False


def ensure_all(db):
    for rx in db.scalars(select(Prescription).where(Prescription.active == True)):  # noqa
        ensure_doses(db, rx, now().date() + timedelta(days=2))
    db.commit()


def counts(db, pid):
    h = {"m": [0, 0], "a": [0, 0], "e": [0, 0]}
    unc = 0
    for t, s in db.execute(select(Dose.scheduled_at, Dose.status).where(Dose.patient_id == pid)).all():
        if s == "taken":
            h[ai.per(t.hour)][0] += 1
        elif s == "missed":
            h[ai.per(t.hour)][1] += 1
        elif s == "unconfirmed":
            unc += 1
    t = sum(v[0] for v in h.values())
    m = sum(v[1] for v in h.values())
    return h, unc, (round(t / (t + m) * 100) if t + m else None)


def has_rx(db, p):
    return db.scalar(select(Prescription.id).where(Prescription.patient_id == p.id, Prescription.active == True)) is not None  # noqa


def max_risk(db, p):
    d = now().date()
    return max(ai.risk(db, p, h, datetime.combine(d, time(h)))[0] for h in (8, 14, 20))


def high_risk(db, p):
    if not has_rx(db, p):
        return False
    return counts(db, p.id)[1] >= 2 or max_risk(db, p) >= 0.6


def has_urgent_symptom(symptoms):
    reported = {str(symptom).strip().casefold() for symptom in symptoms}
    return bool(reported & URGENT_SYMPTOMS)


def run_escalation(db):
    """Reminder at the AI-planned time, 2nd reminder 30 min after the dose time, 'unconfirmed' + doctor alert after 60 min.
    Silence is never recorded as a missed dose."""
    n = now()
    q = select(Dose).where(Dose.status == "pending", Dose.scheduled_at <= n + timedelta(minutes=60))
    for d in db.scalars(q).all():
        p = db.get(Patient, d.patient_id)
        if not d.r1:
            prob, _ = ai.risk(db, p, d.scheduled_at.hour, d.scheduled_at)
            if n >= d.scheduled_at - timedelta(minutes=ai.pol(prob)["lead"]):
                d.r1 = True
                notify(db, p, reminder_text(p, d, prob))
        if not d.r2 and n >= d.scheduled_at + timedelta(minutes=30):
            d.r2 = True
            notify(db, p, f"Second reminder: we have not heard from you about your {d.medicine} (due {hm(d.scheduled_at)}). Please confirm.")
        if n >= d.scheduled_at + timedelta(minutes=60):
            d.status = "unconfirmed"
            db.add(Alert(patient_id=p.id, dose_id=d.id, created_at=n))
            notify(db, p, f"Your {d.medicine} dose ({hm(d.scheduled_at)}) is marked unconfirmed. Your care team has been informed.")
    db.commit()


# ---------- appointments ----------
def appts_on(db, day):
    return list(db.scalars(select(Appointment).where(Appointment.date == day).order_by(Appointment.hour, Appointment.minute, Appointment.id)))


def rows(l):
    return [[sum(1 for a in l if a.hour == h and a.kind == "NEW"), sum(1 for a in l if a.hour == h and a.kind == "FU")] for h in HRS]


def _available_slots(bookings, kind, hour):
    duration = DUR[kind]
    available = []
    for minute in range(0, MINUTES_PER_HOUR, duration):
        start = hour * MINUTES_PER_HOUR + minute
        end = start + duration
        if all(
            end <= appointment.hour * MINUTES_PER_HOUR + appointment.minute
            or appointment.hour * MINUTES_PER_HOUR + appointment.minute + DUR[appointment.kind] <= start
            for appointment in bookings
        ):
            available.append(minute)
    return available


def wait_for(bookings, target):
    target_start = target.hour * MINUTES_PER_HOUR + target.minute
    earlier = sorted(
        (a for a in bookings if (a.hour, a.minute, a.id or 0) <= (target.hour, target.minute, target.id or 0)),
        key=lambda a: (a.hour, a.minute, a.id or 0),
    )
    available_at = 0
    for appointment in earlier:
        scheduled = appointment.hour * MINUTES_PER_HOUR + appointment.minute
        starts = max(scheduled, available_at)
        if appointment is target:
            return starts - target_start
        available_at = starts + DUR[appointment.kind]
    return 0


def stats(l):
    loads = []
    for hour in HRS:
        start = hour * MINUTES_PER_HOUR
        end = start + MINUTES_PER_HOUR
        loads.append(sum(
            max(0, min(a.hour * MINUTES_PER_HOUR + a.minute + DUR[a.kind], end)
                - max(a.hour * MINUTES_PER_HOUR + a.minute, start))
            for a in l
        ))
    wait = round(sum(wait_for(l, a) for a in l) / len(l)) if l else 0
    return {
        "peak": round(max(loads) / MINUTES_PER_HOUR * 100),
        "over": sum(minutes > MINUTES_PER_HOUR for minutes in loads),
        "wait": wait,
    }


def book(db, p, day, pref, urgent=False, source="patient"):
    with BOOKING_LOCK:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 1043629873 + day.toordinal()})
        kind = "FU" if p.visits > 0 else "NEW"
        l = appts_on(db, day)
        use = lambda h: sum(1 for a in l if a.hour == h and a.kind == kind)
        c = []
        for h in LANE[kind]:
            slots = _available_slots(l, kind, h)
            if use(h) < CAP[kind] and slots:
                c.append((h, use(h), slots[0]))
        if not c:
            return None
        h, _, minute = min(c, key=(lambda x: (x[0], x[2])) if urgent else (lambda x: (x[1] + 0.6 * abs(x[0] - pref), x[0], x[2])))
        a = Appointment(patient_id=p.id, kind=kind, date=day, hour=h, minute=minute, urgent=urgent, source=source)
        db.add(a)
        db.flush()
        return a


def book_followup(db, p, days, urgent=False):
    for extra in range(6):  # if that day is full, take the next day
        a = book(db, p, now().date() + timedelta(days=days + extra), 12, urgent, "doctor")
        if a:
            return a


def rebalance(db, day):
    l = appts_on(db, day)
    k = "before:v2:" + day.isoformat()
    if not get_setting(db, k):
        db.add(Setting(key=k, value=json.dumps({"rows": rows(l), "stats": stats(l)})))
    assigned = [a for a in l if a.status != "wait"]
    for a in sorted([x for x in l if x.status == "wait"], key=lambda x: (not x.urgent, x.hour, x.id)):
        opts = []
        for h in LANE[a.kind]:
            count = sum(1 for existing in assigned if existing.kind == a.kind and existing.hour == h)
            slots = _available_slots(assigned, a.kind, h)
            if count < CAP[a.kind] and slots:
                opts.append((h, count, slots[0]))
        if not opts:
            continue
        h, _, minute = min(opts, key=lambda x: (abs(x[0] - a.hour), x[1], x[2]))
        old_hour, old_minute = a.hour, a.minute
        a.hour, a.minute = h, minute
        if (old_hour, old_minute) != (h, minute):
            patient = db.get(Patient, a.patient_id)
            notify(db, patient, f"Butasi Hospital: your appointment on {day:%a %d %b} has changed from {old_hour:02d}:{old_minute:02d} to {h:02d}:{minute:02d}.")
        assigned.append(a)
    db.commit()


def next_appt(db, p):
    return db.scalar(select(Appointment).where(Appointment.patient_id == p.id, Appointment.status != "done",
                     Appointment.date >= now().date()).order_by(Appointment.date, Appointment.hour, Appointment.minute))


def insight(r):
    if r.urgent:
        return "Urgent symptoms reported. Review promptly."
    if r.severity >= 4:
        return "Severe symptoms reported. Review carefully."
    if r.trend == "better":
        return "Improving. Continue planned care and report any worsening."
    if r.adherence is None:
        return "No dose record yet. Review the patient."
    if r.adherence >= 80 and r.unconfirmed < 2:
        return "Taking medicine as prescribed, symptoms persist. Consider reviewing the treatment."
    return "Doses are being missed or unconfirmed. Address adherence before changing the medicine."
