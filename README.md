# SecureVote

A face-authenticated electronic voting system, built as a UP Vidhan Sabha (Uttar Pradesh Legislative Assembly) election demo. Voters verify their identity with their face **and** a one-time code sent to their email before casting a ballot. Ballots are stored without a voter ID (see [Limitations](#limitations) for what this does and does not protect), and election officers control the voting lifecycle (registration → voting → results) through an admin dashboard.

## What it helps with

- Replacing manual ID checks at small-scale elections (student body, club, society, or demo-scale elections) with face-based verification
- Confirming that the person voting is the real, registered person: a live face check plus an email OTP at the booth
- Preventing one person from voting twice: the same Voter ID can't vote twice, and a duplicate-face check blocks most second registrations (the twin option relaxes it)
- Handling identical twins explicitly instead of silently failing on them
- Working in poor lighting (dim rooms, backlight) instead of rejecting every voter
- Storing ballots separately from voter records
- Giving election officers explicit control over the election lifecycle, so registration and voting don't stay open indefinitely or overlap
- Giving the public (not just admins) visibility into turnout and results once declared

## Election lifecycle

An election moves through three phases, controlled from the admin dashboard:

| Phase | What's open | What's locked |
|---|---|---|
| **Registration open** (default) | New voter registration | Voting, ballot casting |
| **Voting open** | Authentication + casting a ballot | Registration |
| **Results declared** | Public results page shows the tally | Registration, voting |

Registration and voting are mutually exclusive by design: once voting opens, the roll is closed. Visiting `/register` or `/vote` outside the matching phase shows a locked-out notice instead of the form, and hitting the underlying API endpoints outside their phase returns an HTTP 403.

## How it works

**Registration** *(only during the "Registration open" phase)*
1. Voter enters a Voter ID (must match the UP format `UP/23/142/0001234`: state/year/constituency code/7-digit number, validated on client and server), name, constituency, and answers **"Do you have a twin?"**.
2. Voter enters an **email address** and verifies it with a 6-digit OTP. Registration is blocked until the email is verified. One email can belong to only one voter, so twins must use different emails.
3. Voter captures a face photo. The browser takes a burst of 5 frames and the server keeps the sharpest one.
4. Quality checks run on the server: image too dark, overexposed, face too small, or blurry are rejected with a clear message. Dim photos are enhanced automatically (see *Low-light handling*).
5. The photo is converted into a 128-dimension face encoding. That encoding is compared against every registered voter:
   - **Very close match** (distance ≤ 0.38): rejected as a duplicate and logged in `flagged_duplicates`.
   - **Close match, but the voter declared a twin**: allowed, both voter records are marked `has_twin`, and a `register_possible_twin` event is written to the audit log for an officer to review.
   - **Close match, no twin declared**: rejected as a duplicate.
6. If accepted, the encoding is encrypted (Fernet/AES) and stored against the Voter ID. Raw photos are discarded unless `SECUREVOTE_STORE_PHOTOS` is enabled.

**Voting** *(only during the "Voting open" phase)*
1. **Step 1, face + liveness.** The voter enters their Voter ID and looks at the camera. The browser captures a burst of ~16 frames over roughly 2 seconds. Eye landmarks are extracted from each frame and the Eye Aspect Ratio (EAR) is tracked, looking for a real blink. The live face is then matched 1-to-1 against the stored encoding for that Voter ID. Voters flagged `has_twin` are matched with a stricter tolerance.
2. **Step 2, email OTP.** After the face passes, a 6-digit code is sent to the voter's registered email. The voter must enter it (5-minute expiry, 5 wrong attempts allowed, resend after 30 seconds).
3. Only after both steps pass is the ballot for the voter's own constituency shown. Access is held in a signed session cookie that expires after 2 minutes.
4. A voter who has already voted gets a specific message ("Your vote was cast on [date] at [time] UTC") using a `voted_at` timestamp that never touches the anonymous ballot record.

**Casting a vote**
1. The voter selects a candidate (restricted to their own constituency) and submits.
2. The voter is atomically marked as voted (`UPDATE ... WHERE has_voted = 0`), so two simultaneous requests can't both succeed. If writing the ballot fails afterwards, the mark is rolled back.
3. The vote is written to a `ballots` table that has no voter-identifying column at all. No column links the two, although timestamps can be matched (see [Limitations](#limitations)).
4. The session is cleared, and a voter marked as voted cannot vote again.

**Public results & turnout**
- `/results` is public. While the phase is "Registration open" or "Voting open" it shows a "not yet declared" notice; once the admin declares results, it shows the party-wise tally as a bar chart.
- The landing page, results page, and admin dashboard show turnout stats: registered voters, votes cast, and turnout %. These are headcounts only, never choices.

**Admin**
- Separate authentication path: username + password (bcrypt-hashed), session via JWT.
- Dashboard shows the current phase (with one-click controls), turnout stats, live tally, voter roll, flagged duplicate-registration attempts, and an audit log (register, possible twin, auth success/fail, OTP success/fail, liveness fail, vote cast, phase changes). The audit log records that an event happened, never which candidate was selected.
- Candidates can be added or removed per constituency. Removing a candidate who already has votes is blocked by a foreign key constraint.
- A voter locked out after repeated failed attempts can be unlocked from the dashboard.
- Results can be exported as a one-page PDF report via `reportlab`.

## Algorithms used

| Task | Algorithm |
|---|---|
| Face detection | HOG (Histogram of Oriented Gradients) + Linear SVM (`dlib.get_frontal_face_detector`) |
| Facial landmarks | 68-point shape predictor (Ensemble of Regression Trees) |
| Face encoding | ResNet-based deep network producing a 128-dimension embedding (pre-trained dlib model) |
| Face matching | Euclidean distance between embeddings |
| Liveness | Eye Aspect Ratio (EAR) blink detection across a frame burst |
| Low-light correction | Adaptive gamma correction + CLAHE on the lightness channel (OpenCV) |
| Blur check | Variance of the Laplacian on the face crop |
| Encoding encryption | Fernet (AES-128-CBC + HMAC-SHA256) |
| OTP storage | HMAC-SHA256 keyed hash (plain OTP is never stored) |
| Admin password | bcrypt |
| Admin session | JWT |

No face model was trained for this project. It uses the pre-trained dlib models. The project's own work is the duplicate detection, twin handling, liveness, low-light handling, OTP flow, and anonymous ballot design built around them.

### Face-match thresholds (`face_engine.py`)

| Constant | Value | Used for |
|---|---|---|
| `HARD_DUPLICATE_TOLERANCE` | 0.38 | Distance at or below this is always a duplicate, even if a twin is declared |
| `DUPLICATE_TOLERANCE` | 0.6 | Registration: distance at or below this is treated as a possible duplicate or twin |
| `MATCH_TOLERANCE` | 0.5 | Normal booth login (1-to-1) |
| `TWIN_MATCH_TOLERANCE` | 0.45 | Stricter booth login for voters flagged `has_twin` |

Lower values are stricter. `face_recognition`'s own default is 0.6.

## Low-light handling

- Server: if the average brightness is low, the image gets adaptive gamma + CLAHE before detection. If no face is found, a forced-enhance retry handles backlit faces.
- Registration quality gates: too dark, overexposed, face too small (under 18% of frame width), or blurry are rejected with an actionable message.
- Best frame: registration takes 5 frames and keeps the sharpest.
- Browser: 640x480 camera with auto exposure/white-balance/focus requests, a live brightness hint, and a **Screen light** button that turns the page white so the display lights the face.

## Technologies used

| Layer | Tech |
|---|---|
| Web framework | FastAPI, Uvicorn |
| Request validation | Pydantic (custom Voter ID validator) |
| Database | MySQL via PyMySQL (Aiven in production) |
| Face detection/encoding | face_recognition models (dlib) |
| Image handling | OpenCV, Pillow, NumPy |
| Encryption at rest | cryptography (Fernet) |
| Admin auth | bcrypt, PyJWT |
| Voter sessions | Starlette SessionMiddleware (signed cookie) |
| OTP email | Brevo transactional email API over HTTPS (SMTP fallback) |
| PDF export | reportlab |
| Frontend | Vanilla HTML/CSS/JS, browser `getUserMedia` API |
| Runtime | Python 3.11.9 |

Face matching, encryption, PDF generation and token signing all run on the host machine. The only external service used is the email provider for OTPs.

## Project structure

```
Secure-Vote/
├── app.py                FastAPI routes (voter-facing + admin + OTP)
├── database.py           MySQL access layer, schema migrations on startup
├── face_engine.py        Quality checks, low-light handling, encoding, matching, duplicates, liveness
├── dlib_backend.py       dlib-based face recognition backend
├── otp_service.py        OTP generation, hashing, expiry/attempt limits, email delivery
├── auth.py               Admin password hashing + JWT
├── schemas.py            Pydantic request models
├── schema.sql            Standalone DB schema (kept in sync with database.py migrations)
├── requirements.txt      Python dependencies
├── test_connection.py    Standalone MySQL connectivity check
├── LICENSE               MIT
├── aiven-ca.pem          CA certificate for the hosted MySQL connection
├── templates/            Jinja2 HTML pages
│   ├── base.html
│   ├── index.html          Landing page + public turnout stats
│   ├── register.html       Registration: twin question, email OTP, face capture
│   ├── vote.html           Face verification, then email OTP
│   ├── ballot.html         Ballot casting
│   ├── results.html        Public results page
│   ├── admin_login.html
│   └── admin_dashboard.html
└── static/
    ├── css/style.css
    └── js/capture.js        Camera, burst capture, light monitor, screen light
```

## Error messages and fixes

| Error shown | Cause | Fix |
|---|---|---|
| "No face detected" | Face not in frame, too far, or lighting too dark/bright | Center the face, improve lighting, or use **Screen light** |
| "Multiple faces detected" | More than one face in frame | Make sure only one face is visible |
| "Too dark" / "overexposed" / "face too small" / "blurry" | Registration quality check failed | Fix lighting, move closer, hold still |
| "No blink detected. This may be a static photo." | Liveness check found no blink | Blink naturally during the ~2 second capture |
| "Face does not match our records for this Voter ID" | Live face doesn't match the stored encoding | Recapture with better lighting/angle |
| "This face is already registered..." | Duplicate check matched an existing voter | Each person can register only once |
| "Could not send the code right now" | Email delivery failed (see Render logs) | Check the Brevo key and verified sender |
| "Incorrect code" / "Code expired" / "Too many wrong attempts" | OTP check failed | Enter the latest code, or resend after 30 seconds |
| "Too many failed attempts. Try again later." | Repeated failures on one Voter ID | Lockout resets automatically (default 5 minutes), or admin unlocks |
| "Registration is closed..." / "Voting is not open..." | Action attempted outside its phase | Wait for the admin to change the phase |
| "Voter ID must match the format..." | Voter ID format wrong | Use `UP/23/142/0001234` |

## Security design notes

- **Encrypted encodings, not photos.** Only a 128-d vector is stored, encrypted with Fernet. Raw photos are not persisted unless `SECUREVOTE_STORE_PHOTOS` is turned on (used for the admin duplicate review screen).
- **Ballots carry no voter ID.** This is not full vote secrecy: see [Limitations](#limitations).
- **Two factors at the booth.** Face + liveness, then an emailed one-time code. Both must pass before a ballot session opens.
- **OTP hardening.** OTPs are stored only as a keyed hash, expire in 5 minutes, allow 5 wrong attempts, have a 30-second resend cooldown, and are capped at 5 sends per hour per email (registration) or per voter (booth).
- **Email ownership is proven at registration.** The registration form cannot be submitted with an email that was not verified in the same session.
- **Atomic double-vote protection.** A voter is claimed with a single conditional UPDATE, so parallel requests can't both vote.
- **Constituency isolation.** A voter can only see and vote for candidates in their own constituency, checked server-side.
- **Phase enforcement is server-side.** Every phase restriction is checked on the API endpoints, not only hidden in the UI.
- **Safe input handling.** Bad base64 image data returns a 400, and the registration success screen is built with DOM text nodes (no `innerHTML` with user input).
- **Liveness via blink (EAR).** Intended to reject still photos; it has not been tested systematically. A video of the real person blinking will pass.

## Limitations

- **Votes can be linked to voters by time.** `voters.voted_at`, `ballots.cast_at` and the `vote_cast` audit entry are written almost simultaneously. Anyone with database access can match them.
- **The twin option can be misused.** Ticking it allows a second registration when the face distance is between 0.38 and 0.6.
- **Lockout counter is not cleared when the lock expires.** After a lockout, one more failed attempt locks the voter again until an admin unlocks or an OTP succeeds.
- **Insecure fallbacks.** If secrets or the admin password are not set, the app uses default values that are visible in the code. Always set them.
- **No rate limit on admin login.**
- **Constituencies on the registration form are hardcoded** to the four seeded ones. Adding a candidate in a new constituency does not add it to the form.
- **No automated tests.**
- **Identical twins** can't be reliably separated by face alone. The twin question, stricter login tolerance, and admin review reduce the risk but don't remove it.
- **Voter ID is only format-checked.** It isn't verified against an official electoral roll, so anyone can register with any well-formed ID.
- **Email proves ownership, not identity.** It shows the email belongs to the person, not that they are the registered citizen.
- **Liveness** is webcam-only and doesn't defeat video replay, masks or deepfakes.
- **No coercion protection.** Someone can be pressured to vote in front of another person.
- **No voter-verifiable receipt.** A voter can't confirm their vote was counted without revealing their choice.
- **Face accuracy varies** with lighting, glasses, age change and webcam quality, and pre-trained dlib models are not equally accurate across all demographics. Tolerances were set by hand, not tuned on a large dataset.
- **Duplicate-face checking is O(N)**. This is fine for hundreds or low thousands of voters, but a larger system would need an indexed vector search (e.g. FAISS).
- **Biometric data is centralized.** If the Fernet key leaks, the stored encodings are exposed.
- **Free-tier hosting** (Render + Brevo) means cold starts, limited CPU/RAM for dlib, and a daily email cap.
- **Not for legally binding elections.** That needs audited secret-ballot guarantees, accessibility support, supervised capture, verifiable tallying, and legal/data-protection compliance (such as India's DPDP Act).

### Future scope

Verify Voter ID against an official roll, add depth or challenge-response anti-spoofing, use an indexed vector search, add end-to-end verifiable voting, and run a security audit and load test.

## Setup

Requires Python 3.11.9 and a running MySQL server.

```bash
git clone https://github.com/Chirag0071/Secure-Vote.git
cd Secure-Vote
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
# create a .env file (see below) before the next step
python test_connection.py        # verify MySQL connectivity
uvicorn app:app --reload
```

Example `.env` for local development:

```
SECUREVOTE_DB_HOST=localhost
SECUREVOTE_DB_PORT=3306
SECUREVOTE_DB_USER=root
SECUREVOTE_DB_PASSWORD=your_mysql_password
SECUREVOTE_DB_NAME=securevote
SECUREVOTE_ADMIN_USERNAME=admin
SECUREVOTE_ADMIN_PASSWORD=choose_a_strong_password
SECUREVOTE_JWT_SECRET=long_random_string_1
SECUREVOTE_SESSION_SECRET=long_random_string_2
SECUREVOTE_OTP_SECRET=long_random_string_3
SECUREVOTE_FERNET_KEY=your_fernet_key
SECUREVOTE_OTP_DEV_MODE=true
SECUREVOTE_HTTPS_ONLY=false
```

Generate the Fernet key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Never commit `.env`.

Tables, columns (including `has_twin`, `contact_verified` and the `otp_codes` table), and the admin account are created and migrated automatically on startup. The election phase defaults to **"Registration open"** on a fresh database.

For local testing without an email provider, set `SECUREVOTE_OTP_DEV_MODE=true`. The OTP is then printed in the server log and shown on screen. **Never enable this in production.**

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `SECUREVOTE_DB_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_NAME` | Yes | MySQL connection |
| `SECUREVOTE_DB_SSL_CA` | Aiven | Path to the CA certificate (e.g. `aiven-ca.pem`) |
| `SECUREVOTE_JWT_SECRET` | Yes | Signs admin JWTs (must not stay at the default) |
| `SECUREVOTE_SESSION_SECRET` | Yes | Signs voter session cookies |
| `SECUREVOTE_FERNET_KEY` | Yes | Encrypts face encodings. Losing it makes stored encodings unreadable |
| `SECUREVOTE_ADMIN_USERNAME`, `SECUREVOTE_ADMIN_PASSWORD` | Yes | Bootstrap admin account |
| `SECUREVOTE_OTP_SECRET` | Yes | Key for hashing OTPs (any long random string) |
| `SECUREVOTE_BREVO_API_KEY` | Yes (production) | Brevo API key used to send OTP emails |
| `SECUREVOTE_EMAIL_FROM` | Yes (production) | Sender address, must be verified in Brevo |
| `SECUREVOTE_OTP_DEV_MODE` | No | `true` only for local testing; `false` in production |
| `SECUREVOTE_HTTPS_ONLY` | No | Marks session cookies secure behind HTTPS |
| `SECUREVOTE_STORE_PHOTOS` | No | Keep registration photos for the admin duplicate-review screen |
| `SECUREVOTE_SMTP_*` | No | Optional SMTP fallback if no Brevo key is set (many hosts block SMTP ports) |
| `SECUREVOTE_ALLOW_MOBILE`, `SECUREVOTE_TWILIO_*` | No | Optional SMS support, disabled by default (email only) |

## Deployment

Deployed on [Render](https://render.com) (app hosting) with [Aiven](https://aiven.io) (managed MySQL) and [Brevo](https://www.brevo.com) (OTP email).

1. Provision a MySQL instance on Aiven and note the host, port, user, password, database name, and CA certificate.
2. In Brevo, create an API key and verify a sender email address.
3. On Render, create a new Web Service pointing at this repo.
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
4. Set the environment variables listed above on Render. Make sure `SECUREVOTE_OTP_DEV_MODE` is `false`.
5. Render's free plan blocks SMTP ports, which is why OTP emails go through Brevo's HTTPS API.
6. `requirements.txt` is saved as UTF-16. If a tool or host has trouble reading it, re-save it as UTF-8.
7. If OTP emails don't arrive, check the Render logs for the line starting `OTP delivery failed (email)`.

## License

MIT, see [`LICENSE`](./LICENSE). This covers SecureVote's own code only; bundled third-party dependencies (e.g. `dlib-bin`, under the Boost Software License) carry their own licenses.
