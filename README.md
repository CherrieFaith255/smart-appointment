# Butasi Hospital: Smart Appointment and AI Prescription System

FastAPI + PostgreSQL backend, JWT login, and two web portals (patient and staff).
Needs Python 3.10+ and a PostgreSQL database.

## 1. Database (pick one)
**A. Docker:** `docker compose up -d`  (creates database `butasi`, user `butasi`, password `butasi`)

**B. PostgreSQL installed on your computer:** open "SQL Shell (psql)" and run
    CREATE USER butasi WITH PASSWORD 'butasi';
    CREATE DATABASE butasi OWNER butasi;

## 2. Run (in the VS Code terminal, inside this folder)
    python -m venv venv
    venv\Scripts\activate          (Mac/Linux: source venv/bin/activate)
    pip install -r requirements.txt
    copy .env.example .env         (Mac/Linux: cp .env.example .env)
    uvicorn backend.main:app --host 0.0.0.0 --port 8000

With `DEMO_MODE=true` (the `.env.example` default), first start creates the tables, loads sample hospital data and trains the AI model. For any non-demo deployment, set `DEMO_MODE=false`; sample patients, sample staff accounts and demo clock controls are then disabled. Production staff accounts must be provisioned separately.
- Patient portal: http://localhost:8000
- Staff portal:   http://localhost:8000/staff.html     (doctor / butasi123, reception / butasi123)
- API documentation (auto-generated): http://localhost:8000/docs
- Phone on the same Wi-Fi: http://YOUR-LAPTOP-IP:8000 (allow Python through Windows Firewall)

## 3. Use your own name and phone
Open backend/seed.py, edit the "Test Patient (edit me)" row (phone format 2567XXXXXXXX), stop the server, then run
    python -m backend.seed --reset
and start the server again. Registering with that number links to the hospital record (follow-up patient).
A number that is not in the registry becomes a new first-visit patient.

## 4. Demo script
1. Patient portal: register, book an appointment (first visits go to the morning lane, follow-ups to the afternoon lane).
2. Staff portal (reception or doctor): press "Separate first visits and follow-ups" and watch the crowding chart improve.
3. Staff portal: "Advance 30 min" a few times. Reminders, second reminders and "unconfirmed" flags appear (patient Messages box and staff alerts).
4. Patient portal: report symptoms as Worse. Staff portal: open the report, read the AI hint, reply, book an earlier follow-up.
5. Doctor: write a prescription. The patient sees it and a booked follow-up. Press "Retrain model" to retrain on the latest dose records.

## 5. What is where
- backend/models.py    database tables (patients, users, prescriptions, doses, appointments, symptom reports, alerts, notifications)
- backend/security.py  password hashing and JWT login, roles (patient, doctor, reception)
- backend/ai.py        prototype logistic-regression dose-risk estimate with a time-based validation split; not clinically validated
- backend/services.py  reminders and escalation plus a rule-based, single-provider appointment scheduler; capacity and wait figures use the configured visit durations
- backend/routes.py    the API
- backend/seed.py      sample data (25 patients, 14 days of dose history, 24 mixed bookings today)
- frontend/            patient and staff pages

## Notes
- SMS messages are saved in the database and printed in the terminal. A real gateway (e.g. Africa's Talking) would be added in services.notify().
- The demo clock is available only with `DEMO_MODE=true`; normal mode always uses system time.
- Registration stores the consent policy version and acceptance timestamp. Failed logins are limited to five per account/IP fingerprint per 15-minute window.
- Rebalanced appointments generate a patient notification. SMS delivery is still simulated: messages are saved in the database and printed in the terminal.
- Change SECRET_KEY in .env before any real use. This is a student project and not a certified medical system.
