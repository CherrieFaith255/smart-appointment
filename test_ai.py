import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from contextlib import redirect_stdout
from io import StringIO

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from . import ai, services
from .models import Appointment, AuditRecord, Base, ConsentRecord, DoctorAssignment, Dose, LoginFailure, Notification, Patient, Prescription, SymptomReport, User
from .routes import DoctorAssignmentUpdate, DoctorSpecialtiesUpdate, PatientDoctorAssignmentUpdate, PatientLookup, PasswordChange, Reg, StaffAccount, StaffUserLookup, Sym, UserToggle, assign_patient_to_doctor, create_staff_user, delete_staff_user, doctor_can_access, overview, patient_summary, register, symptom, toggle_staff_user, update_assignments, update_doctor_specialties
from .security import clear_login_failures, enforce_login_limit, login_fingerprint, record_login_failure


class RiskModelTests(unittest.TestCase):
    def test_unknown_age_is_not_encoded_as_a_young_age_risk(self):
        x = ai.vec(ai.new_state(), "m", 1, 0, datetime(2026, 1, 1, 8))
        self.assertEqual(x[2], 0.0)

    def test_training_features_use_only_outcomes_known_by_dose_time(self):
        scheduled = datetime(2026, 1, 1, 8)
        previous = Dose(
            id=1,
            patient_id=1,
            scheduled_at=scheduled,
            recorded_at=scheduled + timedelta(hours=2),
            status="missed",
        )
        before_recorded = Dose(
            id=2,
            patient_id=1,
            scheduled_at=scheduled + timedelta(hours=1),
            recorded_at=scheduled + timedelta(hours=1, minutes=5),
            status="taken",
        )
        after_recorded = Dose(
            id=3,
            patient_id=1,
            scheduled_at=scheduled + timedelta(hours=3),
            recorded_at=scheduled + timedelta(hours=3, minutes=5),
            status="taken",
        )
        examples = ai._examples([previous, before_recorded, after_recorded], {1: 35}, [])

        self.assertEqual(examples[1][3][0], 0.5)
        self.assertEqual(examples[2][3][0], 0.5)

    def test_training_dose_count_uses_prescriptions_active_on_that_date(self):
        scheduled = datetime(2026, 1, 10, 8)
        dose = Dose(id=1, patient_id=1, scheduled_at=scheduled, status="taken")
        current_rx = Prescription(
            id=1,
            patient_id=1,
            times_per_day=2,
            start_date=scheduled.date(),
            duration_days=14,
            active=False,
        )
        expired_rx = Prescription(
            id=2,
            patient_id=1,
            times_per_day=3,
            start_date=scheduled.date() - timedelta(days=30),
            duration_days=7,
            active=True,
        )

        examples = ai._examples([dose], {1: 35}, [current_rx, expired_rx])

        self.assertEqual(examples[0][3][1], 2)

    def test_risk_ignores_future_and_not_yet_recorded_outcomes(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                patient = Patient(mrn="AI-1", name="Test", phone="256700000001", age=35)
                db.add(patient)
                db.flush()
                rx = Prescription(
                    patient_id=patient.id,
                    medicine="Test",
                    times_per_day=1,
                    start_date=datetime(2026, 1, 1).date(),
                    duration_days=60,
                    generated_until=datetime(2026, 1, 1).date(),
                    active=True,
                )
                db.add(rx)
                target = datetime(2026, 1, 2, 20)
                db.add_all(
                    [
                        Dose(
                            patient_id=patient.id,
                            rx_id=1,
                            medicine="Test",
                            scheduled_at=datetime(2026, 1, 1, 8),
                            recorded_at=datetime(2026, 1, 3, 8),
                            status="missed",
                        ),
                        Dose(
                            patient_id=patient.id,
                            rx_id=1,
                            medicine="Test",
                            scheduled_at=datetime(2026, 1, 4, 8),
                            recorded_at=datetime(2026, 1, 1, 8),
                            status="missed",
                        ),
                    ]
                )
                db.flush()
                ai.M.clf = None
                with_history = ai.risk(db, patient, target.hour, target)[0]
                db.query(Dose).delete()
                db.flush()
                without_history = ai.risk(db, patient, target.hour, target)[0]

                self.assertEqual(with_history, without_history)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()

    def test_training_validation_is_chronological(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                patient = Patient(mrn="AI-2", name="Test", phone="256700000002", age=35)
                db.add(patient)
                db.flush()
                start = datetime(2026, 1, 1, 8)
                rx = Prescription(
                    patient_id=patient.id,
                    medicine="Test",
                    times_per_day=1,
                    start_date=start.date(),
                    duration_days=60,
                    generated_until=start.date(),
                    active=True,
                )
                db.add(rx)
                db.flush()
                db.add_all(
                    [
                        Dose(
                            patient_id=patient.id,
                            rx_id=rx.id,
                            medicine="Test",
                            scheduled_at=start + timedelta(hours=6 * i),
                            recorded_at=start + timedelta(hours=6 * i, minutes=10),
                            status="missed" if i % 2 else "taken",
                        )
                        for i in range(200)
                    ]
                )
                db.flush()

                info = ai.train(db)

                self.assertTrue(info["trained"])
                self.assertEqual(info["train_samples"] + info["validation_samples"], 200)
                self.assertGreater(info["validation_start"], start.date().isoformat())
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()


class SymptomTriageTests(unittest.TestCase):
    def test_red_flag_symptom_is_escalated(self):
        self.assertTrue(services.has_urgent_symptom([" chest pain "]))
        self.assertFalse(services.has_urgent_symptom(["Nausea", "Cough"]))

    def test_insight_does_not_override_urgent_report_with_better_trend(self):
        report = SimpleNamespace(urgent=True, severity=5, trend="better")

        self.assertIn("Urgent", services.insight(report))


class AppointmentSchedulingTests(unittest.TestCase):
    def test_capacity_and_slots_match_one_provider_per_hour(self):
        self.assertEqual(services.CAP, {"NEW": 2, "FU": 5})
        first = SimpleNamespace(kind="NEW", hour=9, minute=0)

        self.assertEqual(services._available_slots([], "NEW", 9), [0, 30])
        self.assertEqual(services._available_slots([first], "NEW", 9), [30])

    def test_load_and_wait_use_hourly_provider_minutes(self):
        appointments = [
            SimpleNamespace(id=1, kind="NEW", hour=9, minute=0),
            SimpleNamespace(id=2, kind="NEW", hour=9, minute=15),
            SimpleNamespace(id=3, kind="NEW", hour=9, minute=30),
        ]

        result = services.stats(appointments)

        self.assertEqual(result["peak"], 150)
        self.assertEqual(result["over"], 1)
        self.assertEqual(result["wait"], 15)


class AccountProtectionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def test_registration_requires_and_records_consent(self):
        body = Reg(name="Test Patient", phone="0700000001", password="secret123", consent=False)
        with self.assertRaises(HTTPException) as error:
            register(body, self.db)
        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(self.db.query(ConsentRecord).count(), 0)

    def test_staff_creation_disablement_and_audit_are_supported(self):
        admin = User(role="admin", username="admin-test", pw_hash="unused")
        self.db.add(admin)
        self.db.flush()

        created = create_staff_user(
            StaffAccount(
                username="Doctor-Test",
                password="strongpass",
                role="doctor",
                specialties=[" Cardiology ", "cardiology", " Internal Medicine "],
            ),
            admin,
            self.db,
        )
        self.assertEqual(created["username"], "doctor-test")
        self.assertEqual(created["specialties"], ["Cardiology", "Internal Medicine"])
        updated = update_doctor_specialties(
            DoctorSpecialtiesUpdate(username="doctor-test", specialties=["Pediatrics"]),
            admin,
            self.db,
        )
        self.assertEqual(updated["specialties"], ["Pediatrics"])

        result = toggle_staff_user(
            UserToggle(username="doctor-test", active=False),
            admin,
            self.db,
        )
        self.assertFalse(result["active"])
        account = self.db.query(User).filter_by(username="doctor-test").one()
        self.assertFalse(account.active)
        self.assertGreaterEqual(self.db.query(AuditRecord).count(), 2)

    def test_admin_can_delete_staff_account_without_deleting_patient_data(self):
        admin = User(role="admin", username="delete-admin", pw_hash="unused")
        doctor = User(role="doctor", username="delete-doctor", pw_hash="unused")
        patient = Patient(mrn="DELETE-1", name="Retained Patient", phone="256700009991")
        self.db.add_all([admin, doctor, patient])
        self.db.flush()
        assignment = DoctorAssignment(doctor_id=doctor.id, patient_id=patient.id)
        prior_audit = AuditRecord(
            created_at=services.now(),
            actor_id=doctor.id,
            action="view",
            entity="patient",
            entity_id=patient.mrn,
        )
        self.db.add_all([assignment, prior_audit])
        self.db.commit()
        doctor_id = doctor.id

        result = delete_staff_user(StaffUserLookup(username=doctor.username), admin, self.db)

        self.assertEqual(result, {"username": "delete-doctor", "deleted": True})
        self.assertIsNone(self.db.get(User, doctor_id))
        self.assertIsNotNone(self.db.query(Patient).filter_by(mrn=patient.mrn).one_or_none())
        self.assertEqual(self.db.query(DoctorAssignment).count(), 0)
        self.assertIsNone(self.db.query(AuditRecord).filter_by(action="view").one().actor_id)
        deletion_audit = self.db.query(AuditRecord).filter_by(action="delete", entity_id="delete-doctor").one()
        self.assertEqual(deletion_audit.actor_id, admin.id)

    def test_staff_deletion_rejects_self_and_patient_accounts(self):
        admin = User(role="admin", username="protected-admin", pw_hash="unused")
        patient = User(role="patient", username="patient-login", pw_hash="unused")
        self.db.add_all([admin, patient])
        self.db.commit()

        with self.assertRaises(HTTPException) as self_error:
            delete_staff_user(StaffUserLookup(username=admin.username), admin, self.db)
        self.assertEqual(self_error.exception.status_code, 400)

        with self.assertRaises(HTTPException) as patient_error:
            delete_staff_user(StaffUserLookup(username=patient.username), admin, self.db)
        self.assertEqual(patient_error.exception.status_code, 404)
        self.assertIsNotNone(self.db.query(User).filter_by(username="patient-login").one_or_none())

    def test_password_confirmation_must_match(self):
        body = Reg(name="Test Patient", phone="0700000001", password="secret123", confirm_password="different123", consent=True)
        with self.assertRaises(HTTPException) as error:
            register(body, self.db)
        self.assertEqual(error.exception.status_code, 400)

    def test_doctor_assignment_restricts_access(self):
        doctor = User(role="doctor", username="assigned-doctor", pw_hash="unused", all_patients=False)
        patient = Patient(mrn="ASSIGNED-1", name="Assigned Patient", phone="256700009991")
        other = Patient(mrn="ASSIGNED-2", name="Other Patient", phone="256700009992")
        self.db.add_all([doctor, patient, other])
        self.db.flush()
        self.db.add(DoctorAssignment(doctor_id=doctor.id, patient_id=patient.id))
        self.db.commit()

        self.assertTrue(doctor_can_access(self.db, doctor, patient))
        self.assertFalse(doctor_can_access(self.db, doctor, other))

    def test_admin_can_switch_doctor_from_all_patients_to_specific_assignments(self):
        admin = User(role="admin", username="admin-assign", pw_hash="unused")
        doctor = User(role="doctor", username="doctor-assign", pw_hash="unused", all_patients=True)
        patient = Patient(mrn="ASSIGN-3", name="Assignment Patient", phone="256700009993")
        self.db.add_all([admin, doctor, patient])
        self.db.flush()

        update_assignments(
            DoctorAssignmentUpdate(username=doctor.username, patient_ids=[patient.mrn]),
            admin,
            self.db,
        )
        self.assertFalse(doctor.all_patients)
        self.assertTrue(doctor_can_access(self.db, doctor, patient))

        update_assignments(
            DoctorAssignmentUpdate(username=doctor.username, all_patients=True),
            admin,
            self.db,
        )
        self.assertTrue(doctor.all_patients)

    def test_reception_patient_summary_contains_scheduling_data_only(self):
        reception = User(role="reception", username="summary-reception", pw_hash="unused")
        doctor = User(role="doctor", username="assigned-clinician", pw_hash="unused")
        patient = Patient(mrn="SUMMARY-1", name="Summary Patient", phone="256700009994", visits=2)
        self.db.add_all([reception, doctor, patient])
        self.db.flush()
        self.db.add(DoctorAssignment(doctor_id=doctor.id, patient_id=patient.id))
        self.db.add(Appointment(
            patient_id=patient.id,
            kind="FU",
            date=services.now().date(),
            hour=10,
            minute=30,
            status="wait",
        ))
        self.db.commit()

        result = patient_summary(PatientLookup(id=patient.mrn), reception, self.db)

        self.assertEqual(result["name"], patient.name)
        self.assertEqual(result["doctors"], ["assigned-clinician"])
        self.assertEqual(result["doctor_details"], [{
            "username": "assigned-clinician",
            "specialties": [],
        }])
        self.assertEqual(result["appointments"][0]["time"], "10:30")
        self.assertNotIn("doses", result)
        self.assertNotIn("prescriptions", result)

    def test_reception_queue_displays_assigned_doctor_specialties(self):
        reception = User(role="reception", username="queue-reception", pw_hash="unused")
        doctor = User(
            role="doctor",
            username="queue-doctor",
            pw_hash="unused",
            specialties='["Cardiology", "Internal Medicine"]',
        )
        patient = Patient(mrn="QUEUE-1", name="Queue Patient", phone="256700009995")
        self.db.add_all([reception, doctor, patient])
        self.db.flush()
        self.db.add(DoctorAssignment(doctor_id=doctor.id, patient_id=patient.id))
        self.db.add(Appointment(
            patient_id=patient.id,
            kind="NEW",
            date=services.now().date(),
            hour=10,
            minute=0,
            status="wait",
        ))
        self.db.commit()

        result = overview(reception, self.db)

        self.assertEqual(result["queue"][0]["doctor"], "queue-doctor (Cardiology, Internal Medicine)")

    def test_admin_can_assign_and_remove_patient_for_doctor(self):
        admin = User(role="admin", username="admin-direct", pw_hash="unused")
        doctor = User(role="doctor", username="doctor-direct", pw_hash="unused", all_patients=False)
        patient = Patient(mrn="DIRECT-1", name="Direct Assignment", phone="256700009995")
        self.db.add_all([admin, doctor, patient])
        self.db.flush()

        result = assign_patient_to_doctor(
            PatientDoctorAssignmentUpdate(username=doctor.username, patient_id=patient.mrn),
            admin,
            self.db,
        )
        self.assertTrue(result["directly_assigned"])
        self.assertTrue(doctor_can_access(self.db, doctor, patient))

        result = assign_patient_to_doctor(
            PatientDoctorAssignmentUpdate(username=doctor.username, patient_id=patient.mrn, assigned=False),
            admin,
            self.db,
        )
        self.assertFalse(result["directly_assigned"])
        self.assertFalse(doctor_can_access(self.db, doctor, patient))

    def test_patient_symptom_report_is_returned_only_to_assigned_doctors(self):
        patient = Patient(mrn="NOTE-1", name="Note Patient", phone="256700009996")
        self.db.add(patient)
        self.db.flush()
        patient_account = User(
            role="patient",
            username=patient.phone,
            pw_hash="unused",
            patient_id=patient.id,
        )
        assigned_doctor = User(
            role="doctor",
            username="note-doctor",
            pw_hash="unused",
            all_patients=False,
        )
        unassigned_doctor = User(
            role="doctor",
            username="global-doctor",
            pw_hash="unused",
            all_patients=True,
        )
        self.db.add_all([patient_account, assigned_doctor, unassigned_doctor])
        self.db.flush()
        self.db.add(DoctorAssignment(doctor_id=assigned_doctor.id, patient_id=patient.id))
        self.db.commit()

        result = symptom(Sym(trend="same", note="Follow-up note"), patient_account, self.db)

        self.assertEqual(result["doctors"], ["note-doctor"])
        self.assertEqual(self.db.query(SymptomReport).count(), 1)
        self.assertEqual(overview(assigned_doctor, self.db)["reports"][0]["pid"], patient.mrn)
        self.assertEqual(overview(unassigned_doctor, self.db)["reports"], [])

    def test_consent_acceptance_can_be_registered(self):
        body = Reg(name="Test Patient", phone="0700000001", password="secret123", consent=True)
        result = register(body, self.db)
        self.assertTrue(result["linked"] is False)
        consent = self.db.query(ConsentRecord).one()
        self.assertEqual(consent.policy_version, "v1")
        self.assertIsNotNone(consent.accepted_at)

    def test_login_failures_are_limited_and_success_can_reset_them(self):
        fingerprint = login_fingerprint("patient", "127.0.0.1")
        for _ in range(5):
            enforce_login_limit(self.db, fingerprint)
            record_login_failure(self.db, fingerprint)

        with self.assertRaises(HTTPException) as error:
            enforce_login_limit(self.db, fingerprint)
        self.assertEqual(error.exception.status_code, 429)

        clear_login_failures(self.db, fingerprint)
        enforce_login_limit(self.db, fingerprint)
        self.assertEqual(self.db.query(LoginFailure).count(), 0)


class AppointmentNotificationTests(unittest.TestCase):
    def test_rebalance_notifies_patient_when_time_changes(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                patient = Patient(mrn="RB-1", name="Rebalance Patient", phone="256700000003", age=35)
                db.add(patient)
                db.flush()
                day = datetime(2026, 1, 1).date()
                fixed = Appointment(patient_id=patient.id, kind="NEW", date=day, hour=8, minute=0, status="in")
                waiting = Appointment(patient_id=patient.id, kind="NEW", date=day, hour=8, minute=0, status="wait")
                db.add_all([fixed, waiting])
                db.commit()
                waiting_id = waiting.id

                with redirect_stdout(StringIO()):
                    services.rebalance(db, day)

                moved = db.get(Appointment, waiting_id)
                notification = db.query(Notification).one()
                self.assertEqual((moved.hour, moved.minute), (8, 30))
                self.assertIn("appointment on Thu 01 Jan has changed", notification.text)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
