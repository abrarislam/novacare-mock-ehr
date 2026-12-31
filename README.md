# NovaCare Mock Epic EHR API

One mock service for both the Action Flow (Part 2) and the ZAF sidebar app (Part 3).

## Run locally
```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```
Interactive docs (good for the demo): http://localhost:8000/docs

## Deploy (pick one, you need a stable public URL)
- **Replit:** new Python Repl, add both files, set Secret `EHR_API_KEY`, run command
  `uvicorn main:app --host 0.0.0.0 --port 8000`, then deploy it so the URL stays up.
- **Render:** new Web Service from a GitHub repo, start command
  `uvicorn main:app --host 0.0.0.0 --port $PORT`, env var `EHR_API_KEY`.
- **ngrok (fallback):** run locally, then `ngrok http 8000`. The URL changes on every restart.

## Auth
Every data endpoint requires the header `X-API-Key: <EHR_API_KEY>` (default `novacare-demo-key`).
Optional header `X-Caller: action-flow` or `X-Caller: zaf-app` shows up in the audit log.

## Endpoints
| Method | Path | Body / query | Notes |
|---|---|---|---|
| GET | /health | | No auth |
| POST | /verify-identity | `{"patient_id","date_of_birth"}` | Same answer for unknown ID or wrong DOB |
| GET | /patients/{id}/appointments | | 404 if unknown; includes `summary_text`, `next_appointment_id` |
| GET | /appointment-slots | `start_date`, `end_date`, `provider`, `limit` | Includes `options_text` and `slot_1_id`...`slot_N_id` |
| PUT | /appointments/{id} | `{"slot_id"}` | 404 bad appt/slot, 409 slot taken; includes `confirmation_text` |
| POST | /admin/reset | | Restores seed data between demo runs |

## Demo data
| Patient | DOB | Use it to show |
|---|---|---|
| PAT-001 | 1985-03-15 | Happy path (3 appointments) |
| PAT-002 | 1972-11-02 | Happy path (2 appointments) |
| PAT-003 | 1990-07-21 | Device-related appointment (CGM review) |
| PAT-004 | 1968-01-30 | No upcoming appointments (empty state) |
| PAT-500 | any | EHR outage (503 + Retry-After) |
| PAT-999 | any | Patient not found (404) |

Dates are generated relative to today, so the data never goes stale.

## Error shape (all errors)
```json
{"error": "slot_unavailable", "message": "That time slot was just taken. Please choose another.", "request_id": "..."}
```
Codes: 400 bad input, 401 bad key, 404 not found, 409 conflict, 429 rate limited (Retry-After), 503 outage (Retry-After).

Set `SIMULATE_OUTAGE=true` to make every data call return 503.

## Quick test
```bash
K="-H X-API-Key:novacare-demo-key -H Content-Type:application/json"
curl -X POST localhost:8000/verify-identity $K -d '{"patient_id":"PAT-001","date_of_birth":"1985-03-15"}'
curl localhost:8000/patients/PAT-001/appointments $K
curl "localhost:8000/appointment-slots?limit=3" $K
curl -X PUT localhost:8000/appointments/APT-101 $K -d '{"slot_id":"SLOT-01"}'
```
