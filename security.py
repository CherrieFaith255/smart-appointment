import os, hashlib, hmac, secrets
from datetime import datetime, timedelta, timezone
import jwt
from fastapi import Depends, Header, HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from .db import get_db
from .models import LoginFailure, User

SECRET = os.environ.get("SECRET_KEY", "change-this-to-a-long-random-string")
LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)


def hash_pw(pw: str) -> str:
    salt = secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120_000).hex()


def check_pw(pw: str, stored: str) -> bool:
    salt, h = stored.split("$")
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120_000).hex(), h)


def login_fingerprint(username: str, remote_addr: str) -> str:
    value = f"{username.strip().casefold()}|{remote_addr or 'unknown'}".encode()
    return hmac.new(SECRET.encode(), value, hashlib.sha256).hexdigest()


def enforce_login_limit(db: Session, fingerprint: str) -> None:
    cutoff = datetime.now() - LOGIN_FAILURE_WINDOW
    query = select(LoginFailure).where(
        LoginFailure.fingerprint == fingerprint,
        LoginFailure.occurred_at >= cutoff,
    )
    failures = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    if failures >= LOGIN_FAILURE_LIMIT:
        oldest = db.scalar(select(func.min(LoginFailure.occurred_at)).where(
            LoginFailure.fingerprint == fingerprint,
            LoginFailure.occurred_at >= cutoff,
        ))
        retry_after = max(1, int((oldest + LOGIN_FAILURE_WINDOW - datetime.now()).total_seconds()))
        raise HTTPException(429, "Too many failed sign-in attempts. Try again later.",
                            headers={"Retry-After": str(retry_after)})


def record_login_failure(db: Session, fingerprint: str) -> None:
    timestamp = datetime.now()
    db.add(LoginFailure(fingerprint=fingerprint, occurred_at=timestamp))
    db.execute(delete(LoginFailure).where(LoginFailure.occurred_at < timestamp - timedelta(days=1)))
    db.commit()


def clear_login_failures(db: Session, fingerprint: str) -> None:
    db.execute(delete(LoginFailure).where(LoginFailure.fingerprint == fingerprint))
    db.commit()


def make_token(user: User) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=8)
    return jwt.encode({"sub": str(user.id), "role": user.role, "exp": exp}, SECRET, algorithm="HS256")


def current_user(authorization: str = Header(None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Please log in.")
    try:
        data = jwt.decode(authorization[7:], SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Your session has expired. Please log in again.")
    user = db.get(User, int(data["sub"]))
    if not user or not user.active:
        raise HTTPException(401, "Please log in.")
    return user


def patient_user(u: User = Depends(current_user)) -> User:
    if u.role != "patient" or not u.active:
        raise HTTPException(403, "Patients only.")
    return u


def staff_user(u: User = Depends(current_user)) -> User:
    if u.role not in ("doctor", "reception", "admin") or not u.active:
        raise HTTPException(403, "Staff only.")
    return u


def doctor_user(u: User = Depends(current_user)) -> User:
    if u.role != "doctor" or not u.active:
        raise HTTPException(403, "Only doctors can do this.")
    return u


def admin_user(u: User = Depends(current_user)) -> User:
    if u.role != "admin" or not u.active:
        raise HTTPException(403, "Only administrators can do this.")
    return u
