import os
import io
import time
import datetime
from contextlib import asynccontextmanager
from typing import Optional
from dotenv import load_dotenv
load_dotenv()
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
import database as db
import face_engine
import auth
import otp_service
from schemas import (RegisterIn, AuthenticateIn, CastVoteIn, ContactIn, ContactVerifyIn, OtpCodeIn)

PHASE_LABELS = {
    "registration": "Registration open",
    "voting": "Voting open",
    "results": "Results declared",
}

AUTH_WINDOW_SECONDS = 120          # ballot session after OTP succeeds
FACE_STEP_WINDOW_SECONDS = 300     # time allowed to type the OTP after the face check
REG_VERIFY_WINDOW_SECONDS = 1800   # how long a registration OTP verification stays valid

def bootstrap():
    db.init_db()
    otp_service.init_table()
    admin_username = os.environ.get("SECUREVOTE_ADMIN_USERNAME", "admin")
    if not db.get_admin(admin_username):
        default_pw = os.environ.get("SECUREVOTE_ADMIN_PASSWORD", "ChangeMe123!")
        db.create_admin(admin_username, auth.hash_password(default_pw))
        print(f"[SecureVote] Created admin user '{admin_username}' / '{default_pw}' -- change this.")
    if not db.list_candidates():
        position = "Member of Legislative Assembly (MLA)"
        constituencies = [
            "Lucknow Cantt",
            "Varanasi North",
            "Agra South",
            "Allahabad West",
        ]
        parties = [
            ("Lok Vikas Party", ["Anil Mishra", "Sunita Sharma", "Rajesh Verma", "Priya Singh"]),
            ("Nyay Morcha",     ["Geeta Yadav", "Mohan Gupta",  "Kavita Tiwari", "Suresh Pandey"]),
            ("Pragati Dal",     ["Vikas Kumar", "Anita Joshi",  "Deepak Saxena", "Meera Chauhan"]),
        ]
        for i, constituency in enumerate(constituencies):
            for party_name, candidates in parties:
                db.add_candidate(candidates[i], party_name, position, constituency)
        print("[SecureVote] Seeded UP Vidhan Sabha candidates across 4 constituencies.")

@asynccontextmanager
async def lifespan(app: FastAPI):
    bootstrap()
    yield

app = FastAPI(title="SecureVote", lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SECUREVOTE_SESSION_SECRET", "dev-session-secret-change-me"),
    session_cookie="securevote_session",
    https_only=os.environ.get("SECUREVOTE_HTTPS_ONLY", "true").lower() == "true",
)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None

def _phase_notice(phase: str) -> str:
    return {
        "registration": "Registration is currently open. Voting has not started yet.",
        "voting": "Voting is currently open. Registration is now closed.",
        "results": "Results have been declared. Registration and voting are closed.",
    }.get(phase, "")

# ---------------- Voter-facing ----------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "stats": db.get_voter_stats(),
            "phase": db.get_election_phase(),
            "phase_label": PHASE_LABELS.get(db.get_election_phase(), ""),
        },
    )

@app.get("/results", response_class=HTMLResponse)
def results_page(request: Request):
    phase = db.get_election_phase()
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "phase": phase,
            "phase_label": PHASE_LABELS.get(phase, ""),
            "declared": phase == "results",
            "tally": db.get_tally() if phase == "results" else [],
            "stats": db.get_voter_stats(),
        },
    )

@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    phase = db.get_election_phase()
    return templates.TemplateResponse(
        request,
        "register.html",
        {"phase": phase, "phase_open": phase == "registration", "phase_notice": _phase_notice(phase)},
    )

@app.post("/api/register/send-otp")
def api_register_send_otp(payload: ContactIn, request: Request):
    if db.get_election_phase() != "registration":
        return JSONResponse({"ok": False, "error": "Registration is closed for this phase of the election."}, status_code=403)

    kind, contact, error = otp_service.normalize_contact(payload.contact)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    if db.get_voter_by_contact(**{kind: contact}):
        return JSONResponse(
            {"ok": False, "error": f"This {kind} is already registered to another voter. Use a different one."},
            status_code=409,
        )

    ok, error, dev_code = otp_service.issue_otp(subject=contact, purpose="register", kind=kind, contact=contact)
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=429)
    body = {"ok": True, "kind": kind, "masked": otp_service.mask_contact(kind, contact)}
    if dev_code:
        body["dev_otp"] = dev_code
    return body

@app.post("/api/register/verify-otp")
def api_register_verify_otp(payload: ContactVerifyIn, request: Request):
    if db.get_election_phase() != "registration":
        return JSONResponse({"ok": False, "error": "Registration is closed for this phase of the election."}, status_code=403)

    kind, contact, error = otp_service.normalize_contact(payload.contact)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    ok, error = otp_service.verify_otp(contact, "register", payload.code)
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    request.session["reg_verified"] = {"contact": contact, "exp": time.time() + REG_VERIFY_WINDOW_SECONDS}
    return {"ok": True}

@app.post("/api/register")
def api_register(payload: RegisterIn, request: Request):
    if db.get_election_phase() != "registration":
        return JSONResponse(
            {"ok": False, "error": "Registration is closed for this phase of the election."}, status_code=403
        )

    voter_id = payload.voter_id.strip()
    name = payload.name.strip()
    constituency = (payload.constituency or "").strip()

    if not voter_id or not name or not constituency:
        return JSONResponse(
            {"ok": False, "error": "Voter ID, name, constituency, and a captured photo are required."}, status_code=400
        )

    kind, contact, error = otp_service.normalize_contact(payload.contact)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    # The email/mobile must have been proven by OTP in THIS browser session.
    verified = request.session.get("reg_verified") or {}
    if verified.get("contact") != contact or time.time() > verified.get("exp", 0):
        return JSONResponse(
            {"ok": False, "error": "Verify your email/mobile with the OTP before registering."}, status_code=403
        )

    if db.get_voter(voter_id):
        return JSONResponse({"ok": False, "error": "This Voter ID is already registered."}, status_code=409)
    if db.get_voter_by_contact(**{kind: contact}):
        return JSONResponse(
            {"ok": False, "error": f"This {kind} is already registered to another voter."}, status_code=409
        )

    try:
        frames = [face_engine.decode_base64_image(img) for img in payload.images]
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # Pick the sharpest single-face frame from the burst, then enforce quality
    # (light, blur, distance) on it before it becomes the stored enrolment.
    best_idx, error = face_engine.pick_best_frame(frames)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    best_image_b64 = payload.images[best_idx]

    encoding, error = face_engine.extract_encoding(frames[best_idx], strict=True)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    store_photos = os.environ.get("SECUREVOTE_STORE_PHOTOS", "false").lower() == "true"
    status, matched_voter_id, distance = face_engine.classify_duplicate(
        encoding, db.list_all_encodings(), payload.has_twin
    )

    if status == "duplicate":
        db.log_event(
            voter_id,
            "register_duplicate_face",
            detail=f"matches existing registration {matched_voter_id} (distance={distance:.3f})",
            ip_address=_client_ip(request),
        )
        if store_photos:
            db.create_flagged_duplicate(
                attempted_voter_id=voter_id,
                attempted_name=name,
                matched_voter_id=matched_voter_id,
                distance=distance,
                photo_base64=best_image_b64,
            )
        return JSONResponse(
            {
                "ok": False,
                "error": "This face is already registered under a different Voter ID. "
                         "If you have a twin, tick 'Yes, I have a twin' and try again.",
            },
            status_code=409,
        )

    if status == "possible_twin":
        # Declared twin + a close-but-not-identical face: let them register, but
        # make both records stricter at the booth and leave a trail for the admin.
        db.set_has_twin(matched_voter_id)
        db.log_event(
            voter_id,
            "register_possible_twin",
            detail=f"declared twin; close to {matched_voter_id} (distance={distance:.3f}) -- review",
            ip_address=_client_ip(request),
        )

    encrypted = face_engine.encrypt_encoding(encoding)
    photo_to_store = best_image_b64 if store_photos else None

    try:
        db.create_voter(
            voter_id, name,
            email=contact if kind == "email" else None,
            mobile=contact if kind == "mobile" else None,
            constituency=constituency,
            encrypted_encoding=encrypted,
            photo_base64=photo_to_store,
            has_twin=payload.has_twin or status == "possible_twin",
        )
    except db.pymysql.err.IntegrityError:
        return JSONResponse({"ok": False, "error": "This Voter ID is already registered."}, status_code=409)

    db.log_event(voter_id, "register", ip_address=_client_ip(request))
    request.session.pop("reg_verified", None)
    return {"ok": True}

@app.get("/vote", response_class=HTMLResponse)
def vote_page(request: Request):
    phase = db.get_election_phase()
    return templates.TemplateResponse(
        request,
        "vote.html",
        {"phase": phase, "phase_open": phase == "voting", "phase_notice": _phase_notice(phase)},
    )

def _voter_contact(voter):
    """(kind, value) of the contact the voter verified at registration, or (None, None)."""
    if voter.get("mobile"):
        return "mobile", voter["mobile"]
    if voter.get("email"):
        return "email", voter["email"]
    return None, None

def _already_voted_response(voter):
    voted_at = voter.get("voted_at")
    when = voted_at.strftime("%d %b %Y at %H:%M UTC") if voted_at else "an earlier session"
    return JSONResponse(
        {"ok": False, "error": f"Your vote was cast on {when}. Each voter may vote only once."},
        status_code=403,
    )

@app.post("/api/authenticate")
def api_authenticate(payload: AuthenticateIn, request: Request):
    """Step 1 of 2 at the booth: face + liveness. On success an OTP is sent; the ballot opens only after step 2."""
    if db.get_election_phase() != "voting":
        return JSONResponse(
            {"ok": False, "error": "Voting is not open right now."}, status_code=403
        )

    voter_id = payload.voter_id.strip()
    frames_b64 = payload.frames or []
    ip = _client_ip(request)

    # Any new face attempt discards a half-finished earlier one.
    request.session.pop("face_verified", None)

    voter = db.get_voter(voter_id)
    if not voter:
        db.log_event(voter_id, "auth_fail", detail="unknown voter_id", ip_address=ip)
        return JSONResponse({"ok": False, "error": "Voter ID not found. Have you registered?"}, status_code=404)

    if db.is_locked(voter):
        db.log_event(voter_id, "auth_fail", detail="locked out", ip_address=ip)
        return JSONResponse(
            {"ok": False, "error": "Too many failed attempts. Try again later or see an election officer."},
            status_code=423,
        )

    if voter["has_voted"]:
        return _already_voted_response(voter)

    if len(frames_b64) < face_engine.MIN_FRAMES_FOR_BLINK:
        return JSONResponse(
            {"ok": False, "error": "Capture a short burst of frames (look at the camera for 2 seconds)."},
            status_code=400,
        )

    contact_kind, contact_value = _voter_contact(voter)
    if not contact_kind:
        return JSONResponse(
            {"ok": False, "error": "No email or mobile number on file for this Voter ID. See an election officer."},
            status_code=409,
        )

    try:
        frames_rgb = [face_engine.decode_base64_image(f) for f in frames_b64]
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    is_live, liveness_reason, liveness_debug = face_engine.check_liveness(frames_rgb)
    if not is_live:
        db.record_failed_attempt(voter_id)
        db.log_event(voter_id, "liveness_fail", detail=liveness_debug, ip_address=ip)
        return JSONResponse({"ok": False, "error": liveness_reason}, status_code=400)

    # Use the middle frame of the burst for the actual identity match
    match_frame = frames_rgb[len(frames_rgb) // 2]
    encoding, error = face_engine.extract_encoding(match_frame)
    if error:
        db.record_failed_attempt(voter_id)
        db.log_event(voter_id, "auth_fail", detail=error, ip_address=ip)
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    tolerance = face_engine.TWIN_MATCH_TOLERANCE if voter.get("has_twin") else face_engine.MATCH_TOLERANCE
    is_match, distance = face_engine.match(encoding, voter["face_encoding"], tolerance=tolerance)
    if not is_match:
        db.record_failed_attempt(voter_id)
        db.log_event(voter_id, "auth_fail", detail=f"distance={distance:.3f}", ip_address=ip)
        return JSONResponse(
            {"ok": False, "error": "Face does not match our records for this Voter ID."}, status_code=401
        )

    db.log_event(voter_id, "auth_success", detail=f"face ok, distance={distance:.3f}; OTP pending", ip_address=ip)

    ok, error, dev_code = otp_service.issue_otp(subject=voter_id, purpose="vote", kind=contact_kind, contact=contact_value)
    if not ok:
        db.log_event(voter_id, "otp_send_fail", detail=error, ip_address=ip)
        return JSONResponse({"ok": False, "error": error}, status_code=429)

    request.session["face_verified"] = {"voter_id": voter_id, "exp": time.time() + FACE_STEP_WINDOW_SECONDS}
    body = {"ok": True, "otp_required": True, "masked": otp_service.mask_contact(contact_kind, contact_value)}
    if dev_code:
        body["dev_otp"] = dev_code
    return body

def _face_verified_voter(request: Request) -> Optional[str]:
    data = request.session.get("face_verified") or {}
    if not data.get("voter_id") or time.time() > data.get("exp", 0):
        return None
    return data["voter_id"]

@app.post("/api/vote/resend-otp")
def api_vote_resend_otp(request: Request):
    if db.get_election_phase() != "voting":
        return JSONResponse({"ok": False, "error": "Voting is not open right now."}, status_code=403)
    voter_id = _face_verified_voter(request)
    if not voter_id:
        return JSONResponse({"ok": False, "error": "Face check expired. Please verify your face again."}, status_code=401)
    voter = db.get_voter(voter_id)
    kind, value = _voter_contact(voter) if voter else (None, None)
    if not kind:
        return JSONResponse({"ok": False, "error": "No contact on file. See an election officer."}, status_code=409)
    ok, error, dev_code = otp_service.issue_otp(subject=voter_id, purpose="vote", kind=kind, contact=value)
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=429)
    body = {"ok": True, "masked": otp_service.mask_contact(kind, value)}
    if dev_code:
        body["dev_otp"] = dev_code
    return body

@app.post("/api/vote/verify-otp")
def api_vote_verify_otp(payload: OtpCodeIn, request: Request):
    """Step 2 of 2: OTP. Only now is the single-use ballot session opened."""
    if db.get_election_phase() != "voting":
        return JSONResponse({"ok": False, "error": "Voting is not open right now."}, status_code=403)
    voter_id = _face_verified_voter(request)
    if not voter_id:
        return JSONResponse({"ok": False, "error": "Face check expired. Please verify your face again."}, status_code=401)

    ip = _client_ip(request)
    voter = db.get_voter(voter_id)
    if not voter:
        return JSONResponse({"ok": False, "error": "Voter not found."}, status_code=404)
    if db.is_locked(voter):
        return JSONResponse({"ok": False, "error": "Too many failed attempts. Try again later."}, status_code=423)
    if voter["has_voted"]:
        return _already_voted_response(voter)

    ok, error = otp_service.verify_otp(voter_id, "vote", payload.code)
    if not ok:
        db.record_failed_attempt(voter_id)
        db.log_event(voter_id, "otp_fail", detail=error, ip_address=ip)
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    db.reset_failed_attempts(voter_id)
    db.log_event(voter_id, "otp_success", ip_address=ip)
    request.session.pop("face_verified", None)
    request.session["authenticated_voter_id"] = voter_id
    request.session["auth_expires"] = time.time() + AUTH_WINDOW_SECONDS
    return {"ok": True}

def _current_authenticated_voter(request: Request) -> Optional[str]:
    voter_id = request.session.get("authenticated_voter_id")
    expires = request.session.get("auth_expires", 0)
    if not voter_id or time.time() > expires:
        return None
    return voter_id

@app.get("/ballot", response_class=HTMLResponse)
def ballot_page(request: Request):
    if db.get_election_phase() != "voting":
        return RedirectResponse("/vote", status_code=303)
    voter_id = _current_authenticated_voter(request)
    if not voter_id:
        return RedirectResponse("/vote", status_code=303)
    voter = db.get_voter(voter_id)
    constituency = voter.get("constituency", "") if voter else ""
    candidates = db.list_candidates(constituency=constituency)
    return templates.TemplateResponse(request, "ballot.html", {"candidates": candidates})

@app.post("/api/cast-vote")
def api_cast_vote(payload: CastVoteIn, request: Request):
    if db.get_election_phase() != "voting":
        return JSONResponse({"ok": False, "error": "Voting is not open right now."}, status_code=403)

    voter_id = _current_authenticated_voter(request)
    if not voter_id:
        return JSONResponse({"ok": False, "error": "Session expired. Please re-authenticate."}, status_code=401)

    voter = db.get_voter(voter_id)
    if not voter:
        return JSONResponse({"ok": False, "error": "This Voter ID has already cast a ballot."}, status_code=403)
    if voter["has_voted"]:
        return _already_voted_response(voter)

    # Only candidates of the voter's OWN constituency are valid (the old check
    # accepted any candidate id, so a crafted request could vote across constituencies).
    candidate_ids = {c["id"] for c in db.list_candidates(constituency=voter.get("constituency", ""))}
    if payload.candidate_id not in candidate_ids:
        return JSONResponse({"ok": False, "error": "Invalid candidate."}, status_code=400)

    # Claim the vote atomically FIRST so a double-click / second tab can't cast twice.
    if not db.mark_voted(voter_id):
        return JSONResponse(
            {"ok": False, "error": "This Voter ID has already cast a ballot."}, status_code=403
        )
    try:
        # Ballot is stored with NO reference to voter_id -- this is the anonymity boundary.
        db.cast_ballot(payload.candidate_id)
    except Exception:
        db.unmark_voted(voter_id)
        raise
    db.log_event(voter_id, "vote_cast", ip_address=_client_ip(request))

    request.session.pop("authenticated_voter_id", None)
    request.session.pop("auth_expires", None)
    return {"ok": True}

# ---------------- Admin-facing ----------------

def _require_admin(request: Request) -> Optional[str]:
    token = request.cookies.get("admin_token")
    if not token:
        return None
    return auth.verify_token(token)

@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return templates.TemplateResponse(request, "admin_login.html")

@app.post("/admin/login")
def admin_login(request: Request, username: str = Form(...), password: str = Form(...)):
    admin = db.get_admin(username)
    if not admin or not auth.verify_password(password, admin["password_hash"]):
        return templates.TemplateResponse(
            request, "admin_login.html", {"error": "Invalid credentials"}, status_code=401
        )

    token = auth.issue_token(username)
    resp = RedirectResponse("/admin/dashboard", status_code=303)
    resp.set_cookie(
        "admin_token",
        token,
        httponly=True,
        samesite="lax",
        secure=os.environ.get("SECUREVOTE_HTTPS_ONLY", "true").lower() == "true",
        max_age=auth.TOKEN_TTL_SECONDS,
    )
    return resp

@app.get("/admin/logout")
def admin_logout():
    resp = RedirectResponse("/admin/login", status_code=303)
    resp.delete_cookie("admin_token")
    return resp

@app.get("/admin/dashboard", response_class=HTMLResponse)
def admin_dashboard(request: Request, error: Optional[str] = None):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)
    phase = db.get_election_phase()
    return templates.TemplateResponse(
        request,
        "admin_dashboard.html",
        {
            "voters": db.list_voters(),
            "tally": db.get_tally(),
            "audit_log": db.get_audit_log(),
            "constituencies": db.list_constituencies(),
            "flagged_duplicates": db.list_flagged_duplicates(),
            "stats": db.get_voter_stats(),
            "phase": phase,
            "phase_label": PHASE_LABELS.get(phase, phase),
            "error": error,
            "now": datetime.datetime.utcnow(),
        },
    )

@app.post("/admin/election-phase")
def admin_set_phase(request: Request, phase: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)
    if phase in db.VALID_PHASES:
        db.set_election_phase(phase)
        db.log_event(None, "phase_change", detail=f"phase set to {phase}", ip_address=_client_ip(request))
    return RedirectResponse("/admin/dashboard", status_code=303)

@app.get("/admin/export/results.pdf")
def admin_export_results_pdf(request: Request):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdfcanvas

    tally = db.get_tally()
    stats = db.get_voter_stats()
    generated_at = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")

    buf = io.BytesIO()
    c = pdfcanvas.Canvas(buf, pagesize=A4)
    width, height = A4
    margin = 20 * mm
    y = height - margin

    c.setFont("Helvetica-Bold", 18)
    c.drawString(margin, y, "SecureVote -- Election Results")
    y -= 10 * mm

    c.setFont("Helvetica", 10)
    c.drawString(margin, y, f"Generated: {generated_at}")
    y -= 6 * mm
    c.drawString(
        margin, y,
        f"Registered voters: {stats['total_registered']}    "
        f"Votes cast: {stats['total_voted']}    "
        f"Turnout: {stats['turnout_pct']}%",
    )
    y -= 12 * mm

    c.setFont("Helvetica-Bold", 12)
    c.drawString(margin, y, "Party")
    c.drawString(width - margin - 30 * mm, y, "Votes")
    y -= 4 * mm
    c.line(margin, y, width - margin, y)
    y -= 8 * mm

    c.setFont("Helvetica", 11)
    if tally:
        for row in tally:
            if y < margin + 20 * mm:
                c.showPage()
                y = height - margin
                c.setFont("Helvetica", 11)
            c.drawString(margin, y, str(row["party"]))
            c.drawRightString(width - margin, y, str(row["votes"]))
            y -= 8 * mm
    else:
        c.drawString(margin, y, "No votes cast yet.")
        y -= 8 * mm

    c.setFont("Helvetica-Oblique", 8)
    c.drawString(margin, margin, "SecureVote demo -- fictional parties, not a real or binding election.")
    c.showPage()
    c.save()
    buf.seek(0)

    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=securevote-results.pdf"},
    )

@app.post("/admin/candidates")
def admin_add_candidate(request: Request, name: str = Form(...), party: str = Form(...), position: str = Form(...), constituency: str = Form(...)):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)
    if name.strip() and party.strip() and position.strip() and constituency.strip():
        db.add_candidate(name.strip(), party.strip(), position.strip(), constituency.strip())
    return RedirectResponse("/admin/dashboard", status_code=303)

@app.post("/admin/candidates/{candidate_id}/delete")
def admin_delete_candidate(candidate_id: int, request: Request):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)
    ok, error = db.delete_candidate(candidate_id)
    if not ok:
        return RedirectResponse(f"/admin/dashboard?error={error}", status_code=303)
    return RedirectResponse("/admin/dashboard", status_code=303)

@app.post("/admin/voters/{voter_id}/unlock")
def admin_unlock_voter(voter_id: str, request: Request):
    if not _require_admin(request):
        return RedirectResponse("/admin/login", status_code=303)
    db.reset_failed_attempts(voter_id)
    return RedirectResponse("/admin/dashboard", status_code=303)

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 5000))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=True)