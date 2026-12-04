"""AI model 1: forgetting-risk model.
A logistic regression trained on the hospital's own dose history (taken / missed).
Each training row is one dose, described by what was known BEFORE that dose.
If there is not enough data yet, a simple hand-weighted score is used instead."""
from math import exp
from datetime import timedelta
from sqlalchemy import select, func, or_
from .models import Dose, Patient, Prescription

FN = ["time-of-day miss rate", "number of daily doses", "age group", "recent missed doses", "evening dose", "weekend"]
HAND = [3.6, 0.4, 0.5, 0.35, 0.0, 0.0]


def per(h):
    return "m" if h < 12 else "a" if h < 17 else "e"


def new_state():
    return {"c": {"m": [0, 0], "a": [0, 0], "e": [0, 0]}, "s": 0}


def step(st, p, taken):
    st["c"][p][0 if taken else 1] += 1
    st["s"] = 0 if taken else st["s"] + 1


def vec(st, p, per_day, age, when):
    t, m = st["c"][p]
    age_group = 1.0 if age is not None and age > 0 and (age > 60 or age < 16) else 0.0
    return [(m + 1) / (t + m + 2), per_day, age_group, min(st["s"], 5),
            1.0 if p == "e" else 0.0, 1.0 if when.weekday() >= 5 else 0.0]


class _M:
    clf = None
    info = {"trained": False, "samples": 0}


M = _M()


def _examples(doses, ages, prescriptions):
    by_patient = {}
    rx_by_patient = {}
    for d in doses:
        by_patient.setdefault(d.patient_id, []).append(d)
    for rx in prescriptions:
        rx_by_patient.setdefault(rx.patient_id, []).append(rx)

    examples = []
    for patient_id, rows in by_patient.items():
        rows.sort(key=lambda d: (d.scheduled_at, d.id or 0))
        history = []
        patient_rx = rx_by_patient.get(patient_id, [])
        for d in rows:
            st = new_state()
            for old in history:
                known_at = old.recorded_at or old.scheduled_at
                if old.status in ("taken", "missed") and known_at <= d.scheduled_at:
                    step(st, per(old.scheduled_at.hour), old.status == "taken")
            day = d.scheduled_at.date()
            per_day = sum(
                rx.times_per_day
                for rx in patient_rx
                if rx.start_date <= day <= rx.start_date + timedelta(days=rx.duration_days - 1)
            ) or 1
            features = vec(st, per(d.scheduled_at.hour), per_day, ages.get(patient_id), d.scheduled_at)
            examples.append((d.scheduled_at, patient_id, d.id or 0, features, 0 if d.status == "taken" else 1))
            history.append(d)
    return sorted(examples, key=lambda row: (row[0], row[1], row[2]))


def train(db):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import accuracy_score, roc_auc_score
    ages = {p.id: p.age for p in db.scalars(select(Patient))}
    prescriptions = list(db.scalars(select(Prescription)))
    q = select(Dose).where(Dose.status.in_(("taken", "missed"))).order_by(Dose.patient_id, Dose.scheduled_at)
    examples = _examples(list(db.scalars(q)), ages, prescriptions)
    X = [row[3] for row in examples]
    y = [row[4] for row in examples]
    if len(y) < 150 or len(set(y)) < 2:
        M.clf = None
        M.info = {"trained": False, "samples": len(y)}
        return M.info
    timestamps = sorted({row[0] for row in examples})
    if len(timestamps) < 2:
        M.clf = None
        M.info = {"trained": False, "samples": len(y)}
        return M.info
    split_at = timestamps[min(max(int(len(timestamps) * 0.75), 1), len(timestamps) - 1)]
    train_rows = [row for row in examples if row[0] < split_at]
    test_rows = [row for row in examples if row[0] >= split_at]
    Xa, ya = [row[3] for row in train_rows], [row[4] for row in train_rows]
    Xb, yb = [row[3] for row in test_rows], [row[4] for row in test_rows]
    if len(set(ya)) < 2 or not yb:
        M.clf = None
        M.info = {"trained": False, "samples": len(y)}
        return M.info
    clf = LogisticRegression(max_iter=1000).fit(Xa, ya)
    rate = sum(y) / len(y)
    auc = roc_auc_score(yb, clf.predict_proba(Xb)[:, 1]) if len(set(yb)) == 2 else None
    M.clf = clf
    M.info = {"trained": True, "samples": len(y), "miss_rate": round(rate * 100),
              "train_samples": len(ya), "validation_samples": len(yb),
              "validation_start": split_at.date().isoformat(),
              "baseline": round((1 - sum(yb) / len(yb)) * 100),
              "accuracy": round(accuracy_score(yb, clf.predict(Xb)) * 100),
              "auc": round(auc, 2) if auc is not None else None,
              "weights": {n: round(float(w), 2) for n, w in zip(FN, clf.coef_[0])}}
    return M.info


def risk(db, patient, hour, when):
    """Returns (probability of forgetting this dose, top reasons)."""
    st = new_state()
    q = select(Dose).where(
        Dose.patient_id == patient.id,
        Dose.status.in_(("taken", "missed")),
        Dose.scheduled_at < when,
        or_(Dose.recorded_at.is_(None), Dose.recorded_at <= when),
    ).order_by(Dose.scheduled_at, Dose.id)
    for d in db.scalars(q):
        step(st, per(d.scheduled_at.hour), d.status == "taken")
    n = db.scalar(select(func.coalesce(func.sum(Prescription.times_per_day), 0)).where(
        Prescription.patient_id == patient.id, Prescription.active.is_(True))) or 1
    x = vec(st, per(hour), n, patient.age, when)
    if M.clf is not None:
        w, b = list(M.clf.coef_[0]), float(M.clf.intercept_[0])
    else:
        w, b = HAND, -2.8
    contrib = [a * c for a, c in zip(w, x)]
    p = 1 / (1 + exp(-(b + sum(contrib))))
    top = [FN[i] for i in sorted(range(len(x)), key=lambda i: -contrib[i])[:2] if contrib[i] > 0.05]
    return p, top


def pol(p):
    if p > 0.6:
        return {"lead": 45, "tone": "Supportive message with SMS backup"}
    if p > 0.35:
        return {"lead": 20, "tone": "Early reminder"}
    return {"lead": 0, "tone": "Standard on-time reminder"}
