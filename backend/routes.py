import json
from datetime import datetime, timedelta, time
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from .db import get_db, now, set_offset, offset_for
from .models import *
from .config import DEMO_MODE
from .security import (
    admin_user,
    check_pw,
    clear_login_failures,
    doctor_user,
    enforce_login_limit,
    hash_pw,
    login_fingerprint,
    make_token,
    patient_user,
    record_login_failure,
    staff_user,
)
from . import ai, services as S

router = APIRouter(prefix="/api")
hm = S.hm
CONSENT_POLICY_VERSION = "v1"


def norm(s):
    s = "".join(c for c in str(s or "") if c.isdigit())
    return "256" + s[1:] if s.startswith("0") else s


class Reg(BaseModel):
    name: str
    phone: str
    email: str = ""
    age: int = 0
    password: str
    confirm_password: str = ""
    consent: bool = False


class Login(BaseModel):
    phone: str
    password: str


class StaffLogin(BaseModel):
    user: str
    pass_: str = Field(default="", alias="pass")
    class Config:
        populate_by_name = True


class StaffLogin2(BaseModel):
    user: str
    password: str = ""


class StaffAccount(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=8, max_length=200)
    role: str = Field(pattern="^(doctor|reception|admin)$")
    all_patients: bool = False
    specialties: List[str] = Field(default_factory=list, max_length=10)


class DoctorSpecialtiesUpdate(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    specialties: List[str] = Field(default_factory=list, max_length=10)


class DoctorAssignmentUpdate(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    patient_ids: List[str] = Field(default_factory=list)
    all_patients: bool = False


class PatientDoctorAssignmentUpdate(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    patient_id: str = Field(min_length=1, max_length=20)
    assigned: bool = True


class PasswordChange(BaseModel):
    password: str = Field(min_length=8, max_length=200)


class StatusUpdate(BaseModel):
    id: int


class AckUpdate(BaseModel):
    id: int


class PatientLookup(BaseModel):
    id: str = Field(min_length=1, max_length=20)


class ReportUpdate(BaseModel):
    rid: int


class ReportReply(BaseModel):
    rid: int
    text: str = Field(min_length=1, max_length=300)


class ClockUpdate(BaseModel):
    set: Optional[str] = None
    add: Optional[int] = Field(default=None, ge=-1440, le=1440)


class UserToggle(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    active: bool


class StaffUserLookup(BaseModel):
    username: str = Field(min_length=3, max_length=40)


def audit(db: Session, actor: Optional[User], action: str, entity: str, entity_id: object):
    db.add(AuditRecord(
        created_at=now(),
        actor_id=actor.id if actor else None,
        action=action,
        entity=entity,
        entity_id=str(entity_id),
    ))


def normalized_specialties(specialties: List[str]) -> List[str]:
    result = []
    seen = set()
    for specialty in specialties:
        value = " ".join(specialty.split())
        if not value:
            continue
        if len(value) > 60:
            raise HTTPException(400, "Each specialty must be 60 characters or fewer.")
        if value.casefold() not in seen:
            result.append(value)
            seen.add(value.casefold())
    return result


def doctor_specialties(doctor: User) -> List[str]:
    specialties = json.loads(doctor.specialties or "[]")
    if not isinstance(specialties, list) or any(not isinstance(item, str) for item in specialties):
        raise ValueError(f"Invalid specialty data for doctor {doctor.username}.")
    return specialties


def doctor_can_access(db: Session, doctor: User, patient: Patient) -> bool:
    if doctor.role != "doctor":
        return False
    if doctor.all_patients:
        return True
    return db.scalar(
        select(DoctorAssignment.id).where(
            DoctorAssignment.doctor_id == doctor.id,
            DoctorAssignment.patient_id == patient.id,
        )
    ) is not None


def assigned_doctors(db: Session, patient_id: int) -> List[User]:
    return db.scalars(
        select(User)
        .join(DoctorAssignment, DoctorAssignment.doctor_id == User.id)
        .where(
            DoctorAssignment.patient_id == patient_id,
            User.role == "doctor",
            User.active.is_(True),
        )
        .order_by(User.username)
    ).all()


def doctor_is_assigned(db: Session, doctor: User, patient_id: int) -> bool:
    return db.scalar(
        select(DoctorAssignment.id).where(
            DoctorAssignment.doctor_id == doctor.id,
            DoctorAssignment.patient_id == patient_id,
        )
    ) is not None


# ---------------- login and register ----------------
@router.post("/register")
def register(b: Reg, db: Session = Depends(get_db)):
    ph = norm(b.phone)
    if not b.consent:
        raise HTTPException(400, "Consent is required to create an account.")
    if b.confirm_password and b.password != b.confirm_password:
        raise HTTPException(400, "Passwords do not match.")
    if not b.name.strip() or len(ph) != 12 or len(b.password) < 8:
        raise HTTPException(400, "Enter your full name, a valid Ugandan phone number and a password of at least 8 characters.")
    p = db.scalar(select(Patient).where(Patient.phone == ph))
    if p and db.scalar(select(User).where(User.patient_id == p.id)):
        raise HTTPException(409, "This phone number already has an account. Please log in.")
    linked = p is not None
    if not p:  # not in the hospital registry: new patient, first visit
        p = Patient(mrn="TMP" + ph, name=b.name.strip(), phone=ph, email=b.email, age=b.age)
        db.add(p)
        db.flush()
        p.mrn = f"BH-{p.id:04d}"
    u = User(role="patient", username=ph, pw_hash=hash_pw(b.password), patient_id=p.id)
    db.add(u)
    db.add(ConsentRecord(patient_id=p.id, accepted_at=datetime.now(), policy_version=CONSENT_POLICY_VERSION))
    db.commit()
    return {"token": make_token(u), "linked": linked, "visits": p.visits}


@router.post("/login")
def login(b: Login, request: Request, db: Session = Depends(get_db)):
    username = norm(b.phone)
    remote_addr = request.client.host if request.client else "unknown"
    fingerprint = login_fingerprint(username, remote_addr)
    enforce_login_limit(db, fingerprint)
    u = db.scalar(select(User).where(User.username == username, User.role == "patient"))
    if not u or not u.active or not check_pw(b.password, u.pw_hash):
        record_login_failure(db, fingerprint)
        raise HTTPException(401, "Phone number or password is incorrect.")
    clear_login_failures(db, fingerprint)
    return {"token": make_token(u)}


@router.post("/staff/login")
def staff_login(b: StaffLogin, request: Request, db: Session = Depends(get_db)):
    username = b.user
    remote_addr = request.client.host if request.client else "unknown"
    fingerprint = login_fingerprint(username, remote_addr)
    enforce_login_limit(db, fingerprint)
    u = db.scalar(select(User).where(User.username == username, User.role.in_(("doctor", "reception", "admin"))))
    if not u or not u.active or not check_pw(b.pass_, u.pw_hash):
        record_login_failure(db, fingerprint)
        raise HTTPException(401, "Incorrect staff credentials.")
    clear_login_failures(db, fingerprint)
    return {"token": make_token(u), "role": u.role}


@router.get("/staff/admin/users")
def list_staff_users(u=Depends(admin_user), db: Session = Depends(get_db)):
    users = db.scalars(select(User).where(User.role.in_(("doctor", "reception", "admin"))).order_by(User.username)).all()
    return {"users": [{
        "username": x.username,
        "role": x.role,
        "active": x.active,
        "is_current": x.id == u.id,
        "specialties": doctor_specialties(x) if x.role == "doctor" else [],
    } for x in users]}


@router.post("/staff/admin/users")
def create_staff_user(b: StaffAccount, u=Depends(admin_user), db: Session = Depends(get_db)):
    username = b.username.strip().casefold()
    if db.scalar(select(User).where(User.username == username)):
        raise HTTPException(409, "That username already exists.")
    if b.role != "doctor" and b.specialties:
        raise HTTPException(400, "Specialties can only be set for doctor accounts.")
    specialties = normalized_specialties(b.specialties)
    all_patients = b.all_patients if b.role == "doctor" else True
    db.add(User(
        role=b.role,
        username=username,
        pw_hash=hash_pw(b.password),
        active=True,
        all_patients=all_patients,
        specialties=json.dumps(specialties),
    ))
    audit(db, u, "create", "staff_user", username)
    db.commit()
    return {"username": username, "role": b.role, "specialties": specialties}


@router.post("/staff/admin/users/specialties")
def update_doctor_specialties(b: DoctorSpecialtiesUpdate, u=Depends(admin_user), db: Session = Depends(get_db)):
    doctor = db.scalar(select(User).where(
        User.username == b.username.strip().casefold(),
        User.role == "doctor",
    ))
    if not doctor:
        raise HTTPException(404, "Doctor account not found.")
    doctor.specialties = json.dumps(normalized_specialties(b.specialties))
    audit(db, u, "update_specialties", "doctor", doctor.username)
    db.commit()
    return {"username": doctor.username, "specialties": doctor_specialties(doctor)}


@router.post("/staff/admin/users/toggle")
def toggle_staff_user(b: UserToggle, u=Depends(admin_user), db: Session = Depends(get_db)):
    account = db.scalar(select(User).where(User.username == b.username.strip().casefold()))
    if not account or account.role not in ("doctor", "reception", "admin"):
        raise HTTPException(404, "Staff account not found.")
    if account.id == u.id and not b.active:
        raise HTTPException(400, "You cannot disable your own account.")
    account.active = b.active
    audit(db, u, "disable" if not b.active else "enable", "staff_user", account.username)
    db.commit()
    return {"username": account.username, "active": account.active}


@router.post("/staff/admin/users/delete")
def delete_staff_user(b: StaffUserLookup, u=Depends(admin_user), db: Session = Depends(get_db)):
    account = db.scalar(select(User).where(User.username == b.username.strip().casefold()))
    if not account or account.role not in ("doctor", "reception", "admin"):
        raise HTTPException(404, "Staff account not found.")
    if account.id == u.id:
        raise HTTPException(400, "You cannot delete your own account.")
    if account.role == "admin" and account.active:
        active_admins = db.scalar(
            select(func.count()).select_from(User).where(User.role == "admin", User.active.is_(True))
        )
        if active_admins <= 1:
            raise HTTPException(400, "You cannot delete the last active administrator.")

    username = account.username
    db.execute(DoctorAssignment.__table__.delete().where(DoctorAssignment.doctor_id == account.id))
    db.execute(AuditRecord.__table__.update().where(AuditRecord.actor_id == account.id).values(actor_id=None))
    audit(db, u, "delete", "staff_user", username)
    db.delete(account)
    db.commit()
    return {"username": username, "deleted": True}


@router.get("/staff/admin/assignments")
def list_assignments(u=Depends(admin_user), db: Session = Depends(get_db)):
    doctors = db.scalars(select(User).where(User.role == "doctor", User.active == True).order_by(User.username)).all()
    patients = db.scalars(select(Patient).order_by(Patient.name)).all()
    result = []
    for doctor in doctors:
        assigned = {
            row.patient_id
            for row in db.scalars(select(DoctorAssignment).where(DoctorAssignment.doctor_id == doctor.id)).all()
        }
        result.append({
            "username": doctor.username,
            "all_patients": doctor.all_patients,
            "specialties": doctor_specialties(doctor),
            "patients": [{"id": p.mrn, "name": p.name, "assigned": p.id in assigned} for p in patients],
        })
    return {"doctors": result}


@router.post("/staff/admin/assignments")
def update_assignments(b: DoctorAssignmentUpdate, u=Depends(admin_user), db: Session = Depends(get_db)):
    doctor = db.scalar(select(User).where(User.username == b.username.strip().casefold(), User.role == "doctor"))
    if not doctor:
        raise HTTPException(404, "Doctor account not found.")
    patient_ids = set(b.patient_ids)
    patients = {p.mrn: p for p in db.scalars(select(Patient)).all()}
    unknown = patient_ids - set(patients)
    if unknown:
        raise HTTPException(400, "Unknown patient number: " + sorted(unknown)[0])
    doctor.all_patients = b.all_patients
    db.execute(DoctorAssignment.__table__.delete().where(DoctorAssignment.doctor_id == doctor.id))
    if not b.all_patients:
        for mrn in patient_ids:
            db.add(DoctorAssignment(doctor_id=doctor.id, patient_id=patients[mrn].id))
    audit(db, u, "update_assignments", "doctor", doctor.username)
    db.commit()
    return {"username": doctor.username, "all_patients": doctor.all_patients, "patient_ids": sorted(patient_ids)}


@router.post("/staff/admin/assign-patient")
def assign_patient_to_doctor(b: PatientDoctorAssignmentUpdate, u=Depends(admin_user), db: Session = Depends(get_db)):
    doctor = db.scalar(select(User).where(
        User.username == b.username.strip().casefold(),
        User.role == "doctor",
        User.active.is_(True),
    ))
    if not doctor:
        raise HTTPException(404, "Active doctor account not found.")
    patient = db.scalar(select(Patient).where(Patient.mrn == b.patient_id.strip()))
    if not patient:
        raise HTTPException(404, "Patient not found.")
    assignment = db.scalar(select(DoctorAssignment).where(
        DoctorAssignment.doctor_id == doctor.id,
        DoctorAssignment.patient_id == patient.id,
    ))
    if b.assigned and not assignment:
        db.add(DoctorAssignment(doctor_id=doctor.id, patient_id=patient.id))
    elif not b.assigned and assignment:
        db.delete(assignment)
    audit(db, u, "assign_patient" if b.assigned else "unassign_patient", "patient", patient.mrn)
    db.commit()
    return {
        "doctor": doctor.username,
        "patient": patient.mrn,
        "directly_assigned": b.assigned,
        "all_patients": doctor.all_patients,
    }


@router.post("/staff/password")
def change_staff_password(b: PasswordChange, u=Depends(staff_user), db: Session = Depends(get_db)):
    u.pw_hash = hash_pw(b.password)
    audit(db, u, "change_password", "staff_user", u.username)
    db.commit()
    return {"updated": True}


# ---------------- patient ----------------
@router.get("/me")
def me(u=Depends(patient_user), db: Session = Depends(get_db)):
    p, n = u.patient, now()
    day0 = datetime.combine(n.date(), time(0))
    ds = db.scalars(select(Dose).where(Dose.patient_id == p.id, Dose.scheduled_at >= day0, Dose.scheduled_at < day0 + timedelta(days=1)).order_by(Dose.scheduled_at)).all()
    nd = db.scalar(select(Dose).where(Dose.patient_id == p.id, Dose.status == "pending").order_by(Dose.scheduled_at))
    nxt = None
    if nd:
        prob, why = ai.risk(db, p, nd.scheduled_at.hour, nd.scheduled_at)
        q = ai.pol(prob)
        nxt = {"med": nd.medicine, "due": hm(nd.scheduled_at), "risk": round(prob * 100), "tone": q["tone"],
               "send": hm(nd.scheduled_at - timedelta(minutes=q["lead"])), "drivers": why or ["no strong risk factor"], "msg": S.reminder_text(p, nd, prob)}
    a = S.next_appt(db, p)
    appt = None
    if a:
        when = "Today" if a.date == n.date() else a.date.strftime("%a %d %b")
        appt = {"t": a.kind, "s": a.status, "when": f"{when}, {a.hour:02d}:{a.minute:02d}",
                "wait": S.wait_for(S.appts_on(db, a.date), a) if a.date == n.date() else 0}
    h, unc, adh = S.counts(db, p.id)
    log = db.scalars(select(Notification).where(Notification.patient_id == p.id).order_by(Notification.id.desc()).limit(5)).all()
    seen = db.scalar(select(SymptomReport.id).where(SymptomReport.patient_id == p.id)) is not None
    return {"id": p.mrn, "name": p.name, "phone": "+" + p.phone, "type": "FU" if p.visits > 0 else "NEW", "clock": hm(n), "hist": h, "next": nxt,
            "doses": [{"i": d.id, "t": hm(d.scheduled_at), "m": d.medicine, "st": d.status, "at": hm(d.recorded_at) if d.recorded_at else None} for d in ds],
            "appt": appt, "log": [{"t": hm(x.created_at), "x": x.text} for x in log], "checkin": (not seen) and S.high_risk(db, p)}


class Book(BaseModel):
    hour: int = 9
    day: int = 0


class AppointmentReschedule(BaseModel):
    day: int = Field(ge=0, le=6)
    hour: int = Field(ge=8, le=15)


@router.post("/book")
def book(b: Book, u=Depends(patient_user), db: Session = Depends(get_db)):
    p = u.patient
    if S.next_appt(db, p):
        raise HTTPException(400, "You already have an appointment.")
    a = S.book(db, p, now().date() + timedelta(days=min(max(b.day, 0), 6)), b.hour)
    if not a:
        raise HTTPException(400, "That clinic lane is full on that day. Please choose another day.")
    S.notify(db, p, f"Butasi Hospital: your {'first visit' if a.kind == 'NEW' else 'follow-up'} is booked for {a.date.strftime('%a %d %b')} at {a.hour:02d}:{a.minute:02d}.")
    db.commit()
    return {}


@router.post("/appointment/cancel")
def cancel_appointment(u=Depends(patient_user), db: Session = Depends(get_db)):
    appointment = S.next_appt(db, u.patient)
    if not appointment:
        raise HTTPException(404, "No active appointment to cancel.")
    db.delete(appointment)
    audit(db, u, "cancel", "appointment", appointment.id)
    S.notify(db, u.patient, "Butasi Hospital: your appointment has been cancelled.")
    db.commit()
    return {"cancelled": True}


@router.post("/appointment/reschedule")
def reschedule_appointment(b: AppointmentReschedule, u=Depends(patient_user), db: Session = Depends(get_db)):
    old = S.next_appt(db, u.patient)
    if not old:
        raise HTTPException(404, "No active appointment to reschedule.")
    db.delete(old)
    db.flush()
    try:
        new = S.book(db, u.patient, now().date() + timedelta(days=b.day), b.hour)
        if not new:
            db.rollback()
            raise HTTPException(400, "That clinic lane is full at the selected time.")
    except HTTPException:
        raise
    audit(db, u, "reschedule", "appointment", new.id)
    S.notify(db, u.patient, f"Butasi Hospital: your appointment is now {new.date.strftime('%a %d %b')} at {new.hour:02d}:{new.minute:02d}.")
    db.commit()
    return {"date": new.date.isoformat(), "hour": new.hour, "minute": new.minute}


class DoseIn(BaseModel):
    i: int
    st: str


@router.post("/dose")
def dose(b: DoseIn, u=Depends(patient_user), db: Session = Depends(get_db)):
    d = db.get(Dose, b.i)
    if not d or d.patient_id != u.patient_id or b.st not in ("taken", "missed") or d.status not in ("pending", "unconfirmed"):
        raise HTTPException(400, "Already recorded.")
    if d.status == "unconfirmed":
        for a in db.scalars(select(Alert).where(Alert.dose_id == d.id)):
            a.open = False
    d.status, d.recorded_at = b.st, now()
    db.commit()
    return {}


class Sym(BaseModel):
    trend: str
    sym: List[str] = []
    sev: int = 1
    note: str = ""


@router.post("/symptom")
def symptom(b: Sym, u=Depends(patient_user), db: Session = Depends(get_db)):
    if b.trend not in ("better", "same", "worse"):
        raise HTTPException(400, "Choose how you feel compared to when you started.")
    p, sev = u.patient, min(5, max(1, b.sev))
    h, unc, adh = S.counts(db, p.id)
    urgent = sev >= 5 or (sev >= 4 and b.trend == "worse") or S.has_urgent_symptom(b.sym)
    recipients = assigned_doctors(db, p.id)
    db.add(SymptomReport(patient_id=p.id, created_at=now(), trend=b.trend, symptoms=json.dumps(b.sym[:12]), severity=sev, note=b.note[:300],
                         urgent=urgent, high_risk=S.high_risk(db, p), adherence=adh, unconfirmed=unc))
    audit(db, u, "submit_symptoms", "patient", p.mrn)
    db.commit()
    return {"doctors": [doctor.username for doctor in recipients]}


# ---------------- staff ----------------
def by_mrn(db, mrn):
    p = db.scalar(select(Patient).where(Patient.mrn == mrn))
    if not p:
        raise HTTPException(400, "Patient not found.")
    return p


@router.get("/staff/overview")
def overview(u=Depends(staff_user), db: Session = Depends(get_db)):
    n = now()
    day = n.date()
    l = S.appts_on(db, day)
    snap = S.get_setting(db, "before:v2:" + day.isoformat())
    snap = json.loads(snap) if snap else {"rows": S.rows(l), "stats": S.stats(l)}
    all_patients = db.scalars(select(Patient).order_by(Patient.id)).all()
    if u.role == "doctor" and not u.all_patients:
        assigned_ids = set(db.scalars(
            select(DoctorAssignment.patient_id).where(DoctorAssignment.doctor_id == u.id)
        ).all())
        all_patients = [p for p in all_patients if p.id in assigned_ids]
        l = [appointment for appointment in l if appointment.patient_id in assigned_ids]
    pats = {p.id: p for p in all_patients}
    doctor_names_by_patient = {patient_id: [] for patient_id in pats}
    if doctor_names_by_patient:
        rows = db.execute(
            select(DoctorAssignment.patient_id, User.username, User.specialties)
            .join(User, User.id == DoctorAssignment.doctor_id)
            .where(
                DoctorAssignment.patient_id.in_(doctor_names_by_patient),
                User.role == "doctor",
                User.active.is_(True),
            )
            .order_by(User.username)
        ).all()
        doctor_display_by_patient = {patient_id: [] for patient_id in pats}
        for patient_id, username, specialties_json in rows:
            doctor_names_by_patient[patient_id].append(username)
            specialties = json.loads(specialties_json or "[]")
            doctor_display_by_patient[patient_id].append(
                f"{username} ({', '.join(specialties)})" if specialties else username
            )
    else:
        doctor_display_by_patient = {}
    reports, alerts, top, model_info = [], [], [], None
    if u.role == "doctor":
        patient_ids = set(pats)
        reports = sorted(db.scalars(
            select(SymptomReport)
            .join(DoctorAssignment, DoctorAssignment.patient_id == SymptomReport.patient_id)
            .where(
                DoctorAssignment.doctor_id == u.id,
                SymptomReport.open == True,
            )
        ).all(), key=lambda r: (not r.urgent, not r.high_risk, -r.id))  # noqa
        alerts = db.execute(select(Alert, Dose).join(Dose, Dose.id == Alert.dose_id).where(Alert.open == True, Alert.patient_id.in_(patient_ids) if patient_ids else False).order_by(Alert.id.desc()).limit(8)).all()  # noqa
        for p in pats.values():
            if S.has_rx(db, p):
                top.append((S.max_risk(db, p), p))
        top = sorted(top, key=lambda x: -x[0])[:5]
        model_info = ai.M.info
    fu_query = select(Appointment).where(Appointment.date > day, Appointment.status == "wait")
    if u.role == "doctor" and not u.all_patients:
        fu_query = fu_query.where(Appointment.patient_id.in_(assigned_ids) if assigned_ids else False)
    fu = [a for a in db.scalars(fu_query.order_by(Appointment.date, Appointment.hour)).all()]
    return {"clock": hm(n), "role": u.role, "demo_mode": DEMO_MODE, "ai": model_info, "kpi": {"before": snap["stats"], "now": S.stats(l)}, "before": snap["rows"], "now": S.rows(l),
            "reports": [{"id": r.id, "pid": pats[r.patient_id].mrn, "name": pats[r.patient_id].name, "at": hm(r.created_at), "trend": r.trend, "sev": r.severity,
                         "sym": json.loads(r.symptoms), "note": r.note, "urgent": r.urgent, "hi": r.high_risk, "adh": r.adherence, "unc": r.unconfirmed, "insight": S.insight(r)} for r in reports],
            "alerts": [{"id": a.id, "name": pats[a.patient_id].name, "med": d.medicine, "t": hm(d.scheduled_at), "at": hm(a.created_at)} for a, d in alerts],
            "top": [{"pid": p.mrn, "name": p.name, "risk": round(r * 100), "tone": ai.pol(r)["tone"], "unc": S.counts(db, p.id)[1]} for r, p in top],
            "patients": [{"id": p.mrn, "name": p.name, "doctors": doctor_names_by_patient[p.id], **({"phone": p.phone, "visits": p.visits} if u.role == "doctor" else {})} for p in pats.values()],
            "queue": [{"id": a.id, "time": f"{a.hour:02d}:{a.minute:02d}", "name": pats[a.patient_id].name, "t": a.kind, "s": a.status, "doctor": ", ".join(doctor_display_by_patient[a.patient_id]) or "Unassigned"} for a in l],
            "fu": [{"name": pats[a.patient_id].name, "d": (a.date - day).days, "time": f"{a.hour:02d}:{a.minute:02d}", "urgent": a.urgent} for a in fu]}


@router.post("/staff/rebalance")
def rebalance(u=Depends(staff_user), db: Session = Depends(get_db)):
    S.rebalance(db, now().date())
    audit(db, u, "rebalance", "appointments", now().date().isoformat())
    return {}


@router.post("/staff/status")
def status(b: StatusUpdate, u=Depends(staff_user), db: Session = Depends(get_db)):
    a = db.get(Appointment, b.id)
    if a:
        a.status = {"wait": "in", "in": "done", "done": "wait"}[a.status]
        if a.status == "done":
            p = db.get(Patient, a.patient_id)
            p.visits = max(p.visits, 1) if a.kind == "NEW" else p.visits
        audit(db, u, "update_status", "appointment", a.id)
        db.commit()
    return {}


@router.post("/staff/clock")
def clock(b: ClockUpdate, u=Depends(staff_user), db: Session = Depends(get_db)):
    if not DEMO_MODE:
        raise HTTPException(404, "Demo clock is disabled.")
    if b.set:
        hh, mm = map(int, b.set.split(":"))
        set_offset(db, offset_for(hh, mm))
    else:
        from .db import _off
        set_offset(db, _off[0] + int(b.add if b.add is not None else 30))
    S.ensure_all(db)
    S.run_escalation(db)
    return {}


@router.post("/staff/ack")
def ack(b: AckUpdate, u=Depends(doctor_user), db: Session = Depends(get_db)):
    a = db.get(Alert, b.id)
    if a:
        p = db.get(Patient, a.patient_id)
        if not doctor_can_access(db, u, p):
            raise HTTPException(403, "This patient is not assigned to you.")
        a.open = False
        audit(db, u, "acknowledge", "alert", a.id)
        db.commit()
    return {}


@router.post("/staff/patient")
def patient_record(b: PatientLookup, u=Depends(doctor_user), db: Session = Depends(get_db)):
    p = by_mrn(db, b.id)
    if not doctor_can_access(db, u, p):
        raise HTTPException(403, "This patient is not assigned to you.")
    h, unc, adh = S.counts(db, p.id)
    day0 = datetime.combine(now().date(), time(0))
    ds = db.scalars(select(Dose).where(Dose.patient_id == p.id, Dose.scheduled_at >= day0, Dose.scheduled_at < day0 + timedelta(days=1)).order_by(Dose.scheduled_at)).all()
    return {"id": p.mrn, "name": p.name, "age": p.age, "h": h, "unc": unc, "adh": adh, "hi": S.high_risk(db, p),
            "doses": [{"t": hm(d.scheduled_at), "m": d.medicine, "st": d.status, "at": hm(d.recorded_at) if d.recorded_at else None} for d in ds]}


@router.post("/staff/patient-summary")
def patient_summary(b: PatientLookup, u=Depends(staff_user), db: Session = Depends(get_db)):
    if u.role != "reception":
        raise HTTPException(403, "Reception staff only.")
    p = by_mrn(db, b.id)
    appointments = db.scalars(
        select(Appointment)
        .where(
            Appointment.patient_id == p.id,
            Appointment.status != "done",
            Appointment.date >= now().date(),
        )
        .order_by(Appointment.date, Appointment.hour, Appointment.minute)
    ).all()
    doctors = assigned_doctors(db, p.id)
    return {
        "id": p.mrn,
        "name": p.name,
        "phone": p.phone,
        "visits": p.visits,
        "doctors": [doctor.username for doctor in doctors],
        "doctor_details": [
            {"username": doctor.username, "specialties": doctor_specialties(doctor)}
            for doctor in doctors
        ],
        "appointments": [
            {
                "date": a.date.isoformat(),
                "time": f"{a.hour:02d}:{a.minute:02d}",
                "kind": a.kind,
                "status": a.status,
            }
            for a in appointments
        ],
    }


class Rx(BaseModel):
    pid: str
    med: str
    freq: int = 1
    days: int = 14
    duration: int = 7


@router.post("/staff/prescribe")
def prescribe(b: Rx, u=Depends(doctor_user), db: Session = Depends(get_db)):
    p = by_mrn(db, b.pid)
    if not doctor_can_access(db, u, p):
        raise HTTPException(403, "This patient is not assigned to you.")
    if not b.med.strip() or b.freq not in (1, 2, 3):
        raise HTTPException(400, "Enter the medicine and how often to take it.")
    n = now()
    rx = Prescription(patient_id=p.id, medicine=b.med.strip(), times_per_day=b.freq, start_date=n.date(), duration_days=max(1, b.duration), generated_until=n.date() - timedelta(days=1))
    db.add(rx)
    db.flush()
    S.ensure_doses(db, rx, n.date() + timedelta(days=2))
    for a in db.scalars(select(Appointment).where(Appointment.patient_id == p.id, Appointment.date == n.date(), Appointment.status != "done")):
        a.status = "done"
    p.visits += 1
    f = S.book_followup(db, p, max(1, b.days))
    S.notify(db, p, f"New prescription: {rx.medicine}, {b.freq}x daily for {rx.duration_days} days. " + (f"Follow-up booked for {f.date.strftime('%a %d %b')} at {f.hour:02d}:{f.minute:02d}." if f else ""))
    audit(db, u, "prescribe", "prescription", rx.id)
    db.commit()
    return {}


@router.post("/staff/reply")
def reply(b: ReportReply, u=Depends(doctor_user), db: Session = Depends(get_db)):
    r = db.get(SymptomReport, b.rid)
    if not r:
        raise HTTPException(404, "Report not found.")
    p = db.get(Patient, r.patient_id)
    if not doctor_is_assigned(db, u, p.id):
        raise HTTPException(403, "This report was not routed to you.")
    S.notify(db, p, "Doctor: " + b.text)
    audit(db, u, "reply", "symptom_report", r.id)
    db.commit()
    return {}


@router.post("/staff/done")
def done(b: ReportUpdate, u=Depends(doctor_user), db: Session = Depends(get_db)):
    r = db.get(SymptomReport, b.rid)
    if r:
        p = db.get(Patient, r.patient_id)
        if not doctor_is_assigned(db, u, p.id):
            raise HTTPException(403, "This report was not routed to you.")
        r.open = False
        audit(db, u, "close", "symptom_report", r.id)
        db.commit()
    return {}


@router.post("/staff/followup")
def followup(b: ReportUpdate, u=Depends(doctor_user), db: Session = Depends(get_db)):
    r = db.get(SymptomReport, b.rid)
    if not r:
        raise HTTPException(400, "Report not found.")
    p = db.get(Patient, r.patient_id)
    if not doctor_is_assigned(db, u, p.id):
        raise HTTPException(403, "This report was not routed to you.")
    for old in db.scalars(select(Appointment).where(Appointment.patient_id == p.id, Appointment.status == "wait", Appointment.date > now().date())):
        db.delete(old)  # replace the routine review with the earlier one
    f = S.book_followup(db, p, 1, r.urgent or r.severity >= 4)
    if f:
        S.notify(db, p, f"Your doctor booked an earlier follow-up: {f.date.strftime('%a %d %b')} at {f.hour:02d}:{f.minute:02d}.")
    audit(db, u, "book_followup", "symptom_report", r.id)
    db.commit()
    return {}


@router.post("/staff/retrain")
def retrain(u=Depends(doctor_user), db: Session = Depends(get_db)):
    return ai.train(db)
