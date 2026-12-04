from datetime import datetime, date as Date
from typing import Optional
from sqlalchemy import String, Text, ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Patient(Base):
    __tablename__ = "patients"
    id: Mapped[int] = mapped_column(primary_key=True)
    mrn: Mapped[str] = mapped_column(String(20), unique=True)  # hospital number, e.g. BH-0001
    name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str] = mapped_column(String(15), unique=True)
    email: Mapped[str] = mapped_column(String(120), default="")
    age: Mapped[int] = mapped_column(default=0)
    visits: Mapped[int] = mapped_column(default=0)  # 0 = first visit, more = follow-up


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(12))  # patient, doctor, reception, admin
    username: Mapped[str] = mapped_column(String(40), unique=True)
    pw_hash: Mapped[str] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(default=True)
    all_patients: Mapped[bool] = mapped_column(default=True)
    specialties: Mapped[str] = mapped_column(Text, default="[]")
    patient_id: Mapped[Optional[int]] = mapped_column(ForeignKey("patients.id"), nullable=True)
    patient: Mapped[Optional[Patient]] = relationship()


class DoctorAssignment(Base):
    __tablename__ = "doctor_assignments"
    id: Mapped[int] = mapped_column(primary_key=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)


class AuditRecord(Base):
    __tablename__ = "audit_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime]
    actor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    entity: Mapped[str] = mapped_column(String(60), index=True)
    entity_id: Mapped[str] = mapped_column(String(60))


class ConsentRecord(Base):
    __tablename__ = "consent_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    accepted_at: Mapped[datetime]
    policy_version: Mapped[str] = mapped_column(String(20))


class LoginFailure(Base):
    __tablename__ = "login_failures"
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    occurred_at: Mapped[datetime] = mapped_column(index=True)


class Prescription(Base):
    __tablename__ = "prescriptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    medicine: Mapped[str] = mapped_column(String(120))
    times_per_day: Mapped[int]
    start_date: Mapped[Date]
    duration_days: Mapped[int]
    generated_until: Mapped[Date]
    active: Mapped[bool] = mapped_column(default=True)


class Dose(Base):
    __tablename__ = "doses"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    rx_id: Mapped[int] = mapped_column(ForeignKey("prescriptions.id"))
    medicine: Mapped[str] = mapped_column(String(120))
    scheduled_at: Mapped[datetime] = mapped_column(index=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending, taken, missed, unconfirmed
    recorded_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    r1: Mapped[bool] = mapped_column(default=False)
    r2: Mapped[bool] = mapped_column(default=False)


class Appointment(Base):
    __tablename__ = "appointments"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    kind: Mapped[str] = mapped_column(String(3))  # NEW or FU
    date: Mapped[Date] = mapped_column(index=True)
    hour: Mapped[int]
    minute: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(8), default="wait")  # wait, in, done
    urgent: Mapped[bool] = mapped_column(default=False)
    source: Mapped[str] = mapped_column(String(10), default="patient")


class SymptomReport(Base):
    __tablename__ = "symptom_reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    created_at: Mapped[datetime]
    trend: Mapped[str] = mapped_column(String(8))
    symptoms: Mapped[str] = mapped_column(Text, default="[]")
    severity: Mapped[int]
    note: Mapped[str] = mapped_column(Text, default="")
    urgent: Mapped[bool] = mapped_column(default=False)
    high_risk: Mapped[bool] = mapped_column(default=False)
    adherence: Mapped[Optional[int]] = mapped_column(nullable=True)
    unconfirmed: Mapped[int] = mapped_column(default=0)
    open: Mapped[bool] = mapped_column(default=True)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    dose_id: Mapped[int] = mapped_column(ForeignKey("doses.id"))
    created_at: Mapped[datetime]
    open: Mapped[bool] = mapped_column(default=True)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    created_at: Mapped[datetime]
    text: Mapped[str] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
