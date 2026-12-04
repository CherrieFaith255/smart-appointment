"""Role-boundary smoke test. Requires the configured hospital database."""
from datetime import datetime
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from .db import SessionLocal, _off, now, set_offset
from .main import app
from .models import (
    Alert,
    Appointment,
    Dose,
    Notification,
    Patient,
    Prescription,
    SymptomReport,
)


def main():
    test_patient = None
    test_report_id = None
    original_offset = None

    with TestClient(app) as client:
        original_offset = _off[0]
        suffix = uuid4().hex[:8]
        with SessionLocal() as db:
            test_patient = Patient(
                mrn=f"ROLE-{suffix}",
                name="Role Test Patient",
                phone=f"999{suffix}",
            )
            db.add(test_patient)
            db.flush()
            report = SymptomReport(
                patient_id=test_patient.id,
                created_at=datetime.now(),
                trend="same",
                symptoms="[]",
                severity=1,
                note="role test",
            )
            db.add(report)
            db.add(
                Appointment(
                    patient_id=test_patient.id,
                    kind="NEW",
                    date=now().date(),
                    hour=15,
                    minute=0,
                    status="wait",
                )
            )
            db.commit()
            test_report_id = report.id
            test_mrn = test_patient.mrn

        try:
            def login(username):
                response = client.post(
                    "/api/staff/login",
                    json={"user": username, "pass": "butasi123"},
                )
                assert response.status_code == 200, response.text
                return {"Authorization": f"Bearer {response.json()['token']}"}

            reception = login("reception")
            doctor = login("doctor")

            response = client.get("/api/staff/overview", headers=reception)
            assert response.status_code == 200, response.text
            overview = response.json()
            assert overview["role"] == "reception"
            for key in ("reports", "alerts", "top"):
                assert overview[key] == [], f"Reception overview exposed {key}"
            assert overview["ai"] is None, "Reception overview exposed AI model data"
            assert overview["patients"]
            assert all(set(patient) == {"id", "name"} for patient in overview["patients"])

            response = client.get("/api/staff/overview", headers=doctor)
            assert response.status_code == 200, response.text
            overview = response.json()
            assert overview["role"] == "doctor"
            assert all(key in overview for key in ("reports", "alerts", "top", "ai"))
            assert overview["ai"] is not None
            assert any(report["id"] == test_report_id for report in overview["reports"])
            assert all({"phone", "visits"} <= set(patient) for patient in overview["patients"])

            doctor_only = (
                ("patient", {"id": test_mrn}),
                ("ack", {"id": -1}),
                ("done", {"rid": -1}),
                ("retrain", {}),
                (
                    "prescribe",
                    {"pid": test_mrn, "med": "Role test medicine", "freq": 1, "days": 7, "duration": 1},
                ),
                ("reply", {"rid": test_report_id, "text": "Role test reply"}),
                ("followup", {"rid": test_report_id}),
            )
            for endpoint, body in doctor_only:
                response = client.post(f"/api/staff/{endpoint}", headers=reception, json=body)
                assert response.status_code == 403, (
                    f"Reception POST /api/staff/{endpoint}: expected 403, "
                    f"got {response.status_code}: {response.text}"
                )

            response = client.post("/api/staff/rebalance", headers=reception, json={})
            assert response.status_code == 200, response.text
            response = client.post(
                "/api/staff/status",
                headers=reception,
                json={"id": next(row["id"] for row in overview["queue"] if row["name"] == "Role Test Patient")},
            )
            assert response.status_code == 200, response.text
            response = client.post("/api/staff/clock", headers=reception, json={"add": -30})
            assert response.status_code == 200, response.text

            for endpoint, body in doctor_only:
                response = client.post(f"/api/staff/{endpoint}", headers=doctor, json=body)
                assert response.status_code == 200, (
                    f"Doctor POST /api/staff/{endpoint}: expected 200, "
                    f"got {response.status_code}: {response.text}"
                )
            print("Role checks passed.")
        finally:
            with SessionLocal() as db:
                if test_patient is not None:
                    patient_id = test_patient.id
                    for model in (Alert, Dose, Appointment, Notification, Prescription, SymptomReport):
                        for row in db.scalars(select(model).where(model.patient_id == patient_id)).all():
                            db.delete(row)
                    db.delete(db.get(Patient, patient_id))
                set_offset(db, original_offset)


if __name__ == "__main__":
    main()
