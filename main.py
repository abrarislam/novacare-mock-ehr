"""
NovaCare Health - Mock Epic EHR API
Simulates the Epic EHR endpoints used by the Zendesk Action Flow (Part 2)
and the ZAF sidebar app (Part 3).

Production notes (talk track for the interview):
- Real Epic uses OAuth 2.0 + SMART on FHIR and FHIR R4 resources (Patient,
  Appointment, Slot). This mock uses a simple API key header so Zendesk
  connections are easy to configure, and returns flat JSON so Action Flow
  variable mapping stays simple.
- Every patient-data access is audit-logged (endpoint, patient_id, caller,
  result) without logging PHI values, to mirror HIPAA audit requirements.
- A per-key rate limiter returns 429 + Retry-After to mirror Epic's
  100 req/s limit (set low here so it can be demoed).
"""

import copy
import json
import os
import time
import uuid
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

API_KEY = os.environ.get("EHR_API_KEY", "novacare-demo-key")
RATE_LIMIT_PER_SEC = int(os.environ.get("RATE_LIMIT_PER_SEC", "20"))
SIMULATE_OUTAGE = os.environ.get("SIMULATE_OUTAGE", "false").lower() == "true"

app = FastAPI(title="NovaCare Mock Epic EHR", version="1.0.0")

# The ZAF app calls through Zendesk's proxy, so CORS is not strictly needed,
# but allowing it makes local testing with zcli easier.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ---------------------------------------------------------------------------
# Seed data. Dates are relative to today so the demo never goes stale.
# ---------------------------------------------------------------------------
def d(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


PATIENTS = {
    "PAT-001": {"dob": "1985-03-15", "name": "Jane Smith"},
    "PAT-002": {"dob": "1972-11-02", "name": "Marcus Lee"},
    "PAT-003": {"dob": "1990-07-21", "name": "Priya Patel"},
    # PAT-004 exists but has no upcoming appointments (empty-state demo).
    "PAT-004": {"dob": "1968-01-30", "name": "Tom Alvarez"},
}

APPOINTMENTS = {
    "APT-101": {"patient_id": "PAT-001", "date": d(2), "time": "10:00 AM", "provider": "Dr. Williams",
                "type": "Follow-up", "location": "Main Campus - Room 204", "status": "confirmed"},
    "APT-102": {"patient_id": "PAT-001", "date": d(9), "time": "2:30 PM", "provider": "Dr. Chen",
                "type": "Lab Work", "location": "North Clinic - Lab 1", "status": "confirmed"},
    "APT-103": {"patient_id": "PAT-001", "date": d(20), "time": "9:00 AM", "provider": "Dr. Williams",
                "type": "Annual Physical", "location": "Main Campus - Room 210", "status": "confirmed"},
    "APT-201": {"patient_id": "PAT-002", "date": d(3), "time": "11:15 AM", "provider": "Dr. Okafor",
                "type": "Cardiology Consult", "location": "Heart Center - Suite 3", "status": "confirmed"},
    "APT-202": {"patient_id": "PAT-002", "date": d(12), "time": "8:45 AM", "provider": "Dr. Okafor",
                "type": "Telehealth Check-in", "location": "Telehealth (video)", "status": "confirmed"},
    "APT-301": {"patient_id": "PAT-003", "date": d(5), "time": "1:00 PM", "provider": "Dr. Rivera",
                "type": "Endocrinology Follow-up", "location": "Main Campus - Room 118", "status": "confirmed"},
    "APT-302": {"patient_id": "PAT-003", "date": d(16), "time": "3:30 PM", "provider": "Dr. Rivera",
                "type": "Device Review (CGM)", "location": "Main Campus - Room 118", "status": "confirmed"},
}

SLOTS = {
    f"SLOT-{i:02d}": {"date": d(day), "time": t, "provider": p, "location": loc, "available": True}
    for i, (day, t, p, loc) in enumerate([
        (1, "9:00 AM", "Dr. Williams", "Main Campus - Room 204"),
        (2, "3:00 PM", "Dr. Chen", "North Clinic - Lab 1"),
        (4, "10:30 AM", "Dr. Okafor", "Heart Center - Suite 3"),
        (6, "1:15 PM", "Dr. Rivera", "Main Campus - Room 118"),
        (7, "8:00 AM", "Dr. Williams", "Main Campus - Room 204"),
        (8, "4:00 PM", "Dr. Chen", "North Clinic - Lab 1"),
        (10, "11:00 AM", "Dr. Okafor", "Telehealth (video)"),
        (11, "2:00 PM", "Dr. Rivera", "Main Campus - Room 118"),
        (13, "9:30 AM", "Dr. Williams", "Main Campus - Room 210"),
        (14, "3:45 PM", "Dr. Chen", "North Clinic - Lab 1"),
    ], start=1)
}


# ---------------------------------------------------------------------------
# Cross-cutting concerns: auth, rate limiting, outage simulation, audit log
# ---------------------------------------------------------------------------
_request_times: dict[str, deque] = defaultdict(deque)


def error(status: int, code: str, message: str, headers: dict | None = None):
    """Consistent error shape: machine-readable code + human-readable message."""
    raise HTTPException(status_code=status, detail={"error": code, "message": message}, headers=headers)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    body = exc.detail if isinstance(exc.detail, dict) else {"error": "error", "message": str(exc.detail)}
    body["request_id"] = getattr(request.state, "request_id", None)
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request.state.request_id = str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


def guard(request: Request, api_key: str | None, patient_id: str | None = None):
    """Run before every data endpoint: auth -> rate limit -> outage check."""
    if api_key != API_KEY:
        error(401, "unauthorized", "Missing or invalid API key.")

    window = _request_times[api_key]
    now = time.monotonic()
    while window and now - window[0] > 1.0:
        window.popleft()
    if len(window) >= RATE_LIMIT_PER_SEC:
        error(429, "rate_limited", "Too many requests. Retry shortly.", headers={"Retry-After": "1"})
    window.append(now)

    # Outage simulation: env flag for the whole API, or a magic patient id.
    if SIMULATE_OUTAGE or patient_id == "PAT-500":
        error(503, "ehr_unavailable", "The EHR system is temporarily unavailable.", headers={"Retry-After": "30"})


def audit(request: Request, action: str, patient_id: str | None, result: str):
    """HIPAA-style access log. Records WHO accessed WHAT and WHEN, never PHI values."""
    print(json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(),
        "request_id": request.state.request_id,
        "action": action,
        "patient_id": patient_id,
        "caller": request.headers.get("X-Caller", "unknown"),  # e.g. "action-flow" or "zaf-app"
        "result": result,
    }), flush=True)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


class VerifyRequest(BaseModel):
    patient_id: str
    date_of_birth: str  # YYYY-MM-DD


@app.post("/verify-identity")
def verify_identity(body: VerifyRequest, request: Request, x_api_key: str | None = Header(None)):
    pid = body.patient_id.strip().upper()
    guard(request, x_api_key, pid)
    patient = PATIENTS.get(pid)
    verified = bool(patient and patient["dob"] == body.date_of_birth.strip())
    audit(request, "verify_identity", pid, "verified" if verified else "not_verified")
    # Same response for "unknown patient" and "wrong DOB" so the API can't be
    # used to discover which patient IDs exist.
    return {"verified": verified, "patient_id": pid}


@app.get("/patients/{patient_id}/appointments")
def get_appointments(patient_id: str, request: Request, x_api_key: str | None = Header(None)):
    pid = patient_id.strip().upper()
    guard(request, x_api_key, pid)
    if pid not in PATIENTS:
        audit(request, "get_appointments", pid, "patient_not_found")
        error(404, "patient_not_found", "No patient found with that ID.")

    today = date.today().isoformat()
    appts = sorted(
        [{"appointment_id": aid, **{k: v for k, v in a.items() if k != "patient_id"}}
         for aid, a in APPOINTMENTS.items()
         if a["patient_id"] == pid and a["date"] >= today and a["status"] != "cancelled"],
        key=lambda a: a["date"],
    )
    audit(request, "get_appointments", pid, f"returned_{len(appts)}")
    return {
        "patient_id": pid,
        "count": len(appts),
        "appointments": appts,
        # Flat helpers make Action Flow mapping easy (no looping needed).
        "next_appointment_id": appts[0]["appointment_id"] if appts else None,
        "summary_text": "\n".join(
            f"{a['appointment_id']}: {a['date']} {a['time']} - {a['type']} with {a['provider']} ({a['location']})"
            for a in appts) or "No upcoming appointments.",
    }


@app.get("/appointment-slots")
def get_slots(
    request: Request,
    start_date: str = Query(default_factory=lambda: date.today().isoformat()),
    end_date: str = Query(default_factory=lambda: (date.today() + timedelta(days=14)).isoformat()),
    provider: str | None = None,
    limit: int = 5,
    x_api_key: str | None = Header(None),
):
    guard(request, x_api_key)
    try:
        if date.fromisoformat(start_date) > date.fromisoformat(end_date):
            error(400, "invalid_date_range", "start_date must be on or before end_date.")
    except ValueError:
        error(400, "invalid_date_format", "Dates must be YYYY-MM-DD.")

    slots = [
        {"slot_id": sid, **{k: v for k, v in s.items() if k != "available"}}
        for sid, s in SLOTS.items()
        if s["available"] and start_date <= s["date"] <= end_date
        and (provider is None or s["provider"].lower() == provider.lower())
    ][:max(1, min(limit, 10))]
    return {
        "count": len(slots),
        "slots": slots,
        # Pre-formatted text for presenting options in a conversation.
        "options_text": "\n".join(
            f"{i}. {s['date']} at {s['time']} with {s['provider']} ({s['location']})"
            for i, s in enumerate(slots, start=1)) or "No open slots in that date range.",
        # Flat ids so the flow can map "option 1/2/3" without loops.
        **{f"slot_{i}_id": s["slot_id"] for i, s in enumerate(slots, start=1)},
    }


class RescheduleRequest(BaseModel):
    slot_id: str


@app.put("/appointments/{appointment_id}")
def reschedule(appointment_id: str, body: RescheduleRequest, request: Request,
               x_api_key: str | None = Header(None)):
    aid = appointment_id.strip().upper()
    appt = APPOINTMENTS.get(aid)
    guard(request, x_api_key, appt["patient_id"] if appt else None)
    if not appt:
        audit(request, "reschedule", None, "appointment_not_found")
        error(404, "appointment_not_found", "No appointment found with that ID.")

    slot = SLOTS.get(body.slot_id.strip().upper())
    if not slot:
        audit(request, "reschedule", appt["patient_id"], "slot_not_found")
        error(404, "slot_not_found", "That time slot does not exist.")
    if not slot["available"]:
        audit(request, "reschedule", appt["patient_id"], "slot_taken")
        error(409, "slot_unavailable", "That time slot was just taken. Please choose another.")

    previous = {"date": appt["date"], "time": appt["time"], "provider": appt["provider"]}
    slot["available"] = False
    appt.update({"date": slot["date"], "time": slot["time"], "provider": slot["provider"],
                 "location": slot["location"], "status": "rescheduled"})
    confirmation = f"CNF-{uuid.uuid4().hex[:8].upper()}"
    audit(request, "reschedule", appt["patient_id"], "rescheduled")
    return {
        "success": True,
        "confirmation_number": confirmation,
        "appointment_id": aid,
        "previous": previous,
        "new": {k: appt[k] for k in ("date", "time", "provider", "location")},
        "confirmation_text": (f"Your appointment is moved to {appt['date']} at {appt['time']} "
                              f"with {appt['provider']} ({appt['location']}). "
                              f"Confirmation number: {confirmation}."),
    }


INSURANCE = {
    "PAT-001": {"coverage_status": "active", "plan_name": "BlueShield PPO Gold", "member_id_last4": "4821",
                "copay": "$25 primary care, $50 specialist", "effective_through": d(180),
                "preauth_required_for": []},
    "PAT-002": {"coverage_status": "active", "plan_name": "Aetna HMO Silver", "member_id_last4": "7730",
                "copay": "$30 primary care, $60 specialist", "effective_through": d(90),
                "preauth_required_for": ["Cardiology Consult"]},
    "PAT-003": {"coverage_status": "inactive", "plan_name": "UnitedHealth EPO", "member_id_last4": "1195",
                "copay": None, "effective_through": d(-10),
                "preauth_required_for": []},
    # PAT-004 has no insurance on file.
}


@app.get("/patients/{patient_id}/insurance")
def get_insurance(patient_id: str, request: Request, x_api_key: str | None = Header(None)):
    pid = patient_id.strip().upper()
    guard(request, x_api_key, pid)
    if pid not in PATIENTS:
        audit(request, "get_insurance", pid, "patient_not_found")
        error(404, "patient_not_found", "No patient found with that ID.")

    ins = INSURANCE.get(pid)
    if not ins:
        audit(request, "get_insurance", pid, "no_insurance_on_file")
        return {"patient_id": pid, "coverage_status": "none_on_file", "preauth_required": False,
                "summary_text": "We don't have insurance on file for you. You can add it in the patient portal "
                                "under Insurance > My plans."}

    audit(request, "get_insurance", pid, ins["coverage_status"])
    preauth = ins["preauth_required_for"]
    if ins["coverage_status"] == "active":
        summary = (f"Your {ins['plan_name']} plan is active through {ins['effective_through']}. "
                   f"Co-pays: {ins['copay']}.")
        if preauth:
            summary += f" Pre-authorization is required for: {', '.join(preauth)}."
    else:
        summary = (f"Your {ins['plan_name']} plan shows as inactive since {ins['effective_through']}. "
                   "Please update your insurance in the patient portal or contact our team.")
    return {
        "patient_id": pid,
        "coverage_status": ins["coverage_status"],
        "plan_name": ins["plan_name"],
        "member_id_last4": ins["member_id_last4"],  # never the full member ID
        "copay": ins["copay"],
        "effective_through": ins["effective_through"],
        "preauth_required": bool(preauth),
        "preauth_required_for": preauth,
        "summary_text": summary,
    }


_SEED = (copy.deepcopy(APPOINTMENTS), copy.deepcopy(SLOTS))


@app.post("/admin/reset")
def reset(x_api_key: str | None = Header(None)):
    """Restore the original seed data between demo runs."""
    if x_api_key != API_KEY:
        error(401, "unauthorized", "Missing or invalid API key.")
    APPOINTMENTS.clear(); APPOINTMENTS.update(copy.deepcopy(_SEED[0]))
    SLOTS.clear(); SLOTS.update(copy.deepcopy(_SEED[1]))
    return {"reset": True}
