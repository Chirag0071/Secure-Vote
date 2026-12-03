import base64
import io
import math
import os
import cv2
import numpy as np
import dlib_backend as face_recognition
from PIL import Image
from cryptography.fernet import Fernet

KEY_PATH = os.path.join(os.path.dirname(__file__), "secret.key")

MATCH_TOLERANCE = 0.5          # voting-time 1:1 check
TWIN_MATCH_TOLERANCE = 0.45    # stricter 1:1 check for voters who declared a twin
DUPLICATE_TOLERANCE = 0.6      # registration-time 1:N check, deliberately looser
# Below this distance two faces are treated as the SAME person even if the
# registrant says they have a twin (a re-registration by the same face is
# normally well under 0.4; even identical twins are usually above it).
HARD_DUPLICATE_TOLERANCE = 0.38

RELATIVE_DROP_THRESHOLD = 0.08
MIN_FRAMES_FOR_BLINK = 3

# ---- Image quality / low-light handling ----
LOW_LIGHT_LUMA = 95            # mean brightness (0-255) below which we auto-brighten
TARGET_LUMA = 110.0            # brightness the gamma correction aims for
MIN_USABLE_LUMA = 30           # darker than this = nothing recoverable, ask for light
MAX_USABLE_LUMA = 225          # brighter than this = washed out / overexposed
MIN_FACE_FRACTION = 0.18       # face width / image width; smaller = "move closer"
MIN_SHARPNESS = 30.0           # variance of Laplacian on the face crop; lower = blurry
MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_IMAGE_SIDE = 1280

NO_FACE_MSG = "No face detected. Face the camera, move closer and make sure there is light on your face."
MULTI_FACE_MSG = "Multiple faces detected. Only one person should be in frame."


def _get_or_create_key():
    env_key = os.environ.get("SECUREVOTE_FERNET_KEY")
    if env_key:
        return env_key.encode()

    if os.path.exists(KEY_PATH):
        with open(KEY_PATH, "rb") as f:
            return f.read()

    key = Fernet.generate_key()
    with open(KEY_PATH, "wb") as f:
        f.write(key)
    print(
        "[SecureVote] No SECUREVOTE_FERNET_KEY set -- generated one at "
        f"{KEY_PATH}. On Render (or any host with an ephemeral filesystem), "
        "set SECUREVOTE_FERNET_KEY explicitly or this key -- and every "
        "registered voter's face data -- will be lost on the next redeploy."
    )
    return key


_fernet = Fernet(_get_or_create_key())


def warm_up():
    blank = np.zeros((10, 10, 3), dtype=np.uint8)
    face_recognition.face_locations(blank, model="hog")


def decode_base64_image(b64_string):
    """
    Accepts a data URL or raw base64 string, returns an RGB numpy array.
    Raises ValueError (never a raw decoder exception) for bad / oversized input
    so the API can answer 400 instead of crashing with a 500.
    """
    try:
        if "," in b64_string:
            b64_string = b64_string.split(",", 1)[1]
        img_bytes = base64.b64decode(b64_string, validate=False)
        if len(img_bytes) > MAX_IMAGE_BYTES:
            raise ValueError("Image too large.")
        image = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    except ValueError:
        raise
    except Exception:
        raise ValueError("Invalid image data.")

    longest = max(image.size)
    if longest > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / float(longest)
        image = image.resize((int(image.width * scale), int(image.height * scale)))
    return np.array(image)


# ---------------------------------------------------------------------------
# Lighting / quality helpers
# ---------------------------------------------------------------------------

def _luma(image_rgb):
    return float(cv2.cvtColor(image_rgb, cv2.COLOR_RGB2GRAY).mean())


def enhance_low_light(image_rgb, force=False):
    """
    Brightens a dark frame (adaptive gamma) and then evens out local contrast
    (CLAHE on the lightness channel only, so skin colour isn't distorted).
    Frames that are already bright enough are returned untouched unless
    force=True -- force is used as a second attempt for backlit faces.
    """
    luma = _luma(image_rgb)
    if luma >= LOW_LIGHT_LUMA and not force:
        return image_rgb

    out = image_rgb
    if luma < LOW_LIGHT_LUMA:
        gamma = math.log(TARGET_LUMA / 255.0) / math.log(max(luma, 1.0) / 255.0)
        gamma = min(1.0, max(0.35, gamma))
        lut = (np.power(np.linspace(0.0, 1.0, 256), gamma) * 255.0).astype(np.uint8)
        out = cv2.LUT(out, lut)

    lab = cv2.cvtColor(out, cv2.COLOR_RGB2LAB)
    l_channel, a_channel, b_channel = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    lab = cv2.merge((clahe.apply(l_channel), a_channel, b_channel))
    return cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)


def prepare_image(image_rgb):
    """Returns (image_to_use, was_enhanced). Bright-enough frames pass through unchanged."""
    if _luma(image_rgb) < LOW_LIGHT_LUMA:
        return enhance_low_light(image_rgb), True
    return image_rgb, False


def _sharpness(image_rgb, rect):
    """Variance of the Laplacian over the face crop -- low means blur."""
    h, w = image_rgb.shape[:2]
    top, bottom = max(0, rect.top()), min(h, rect.bottom())
    left, right = max(0, rect.left()), min(w, rect.right())
    crop = image_rgb[top:bottom, left:right]
    if crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _detect(image_rgb):
    """Face detection with a backlit-face fallback. Returns (locations, image_used)."""
    locations = face_recognition.face_locations(image_rgb, model="hog")
    if locations:
        return locations, image_rgb
    boosted = enhance_low_light(image_rgb, force=True)
    return face_recognition.face_locations(boosted, model="hog"), boosted


def pick_best_frame(frames_rgb):
    """
    For registration bursts: returns (index_of_sharpest_single_face_frame, None),
    or (None, error_message) if no frame contains exactly one face.
    """
    best_idx, best_score = None, -1.0
    last_error = NO_FACE_MSG
    for i, frame in enumerate(frames_rgb):
        prepared, _ = prepare_image(frame)
        locations, used = _detect(prepared)
        if len(locations) == 0:
            last_error = NO_FACE_MSG
            continue
        if len(locations) > 1:
            last_error = MULTI_FACE_MSG
            continue
        score = _sharpness(used, locations[0])
        if score > best_score:
            best_idx, best_score = i, score
    if best_idx is None:
        return None, last_error
    return best_idx, None


def extract_encoding(image_rgb, strict=False):
    """
    Returns (encoding, error). strict=True is used at REGISTRATION: it also
    rejects frames that are too dark / overexposed / blurry / too far away,
    because a bad enrolment photo causes false rejections at the booth later.
    """
    if strict:
        raw_luma = _luma(image_rgb)
        if raw_luma < MIN_USABLE_LUMA:
            return None, "Too dark. Move to a brighter place, face a light, or turn on 'Screen light'."
        if raw_luma > MAX_USABLE_LUMA:
            return None, "Image is overexposed. Move away from direct light or a bright window behind you."

    prepared, _ = prepare_image(image_rgb)
    locations, used = _detect(prepared)

    if len(locations) == 0:
        return None, NO_FACE_MSG
    if len(locations) > 1:
        return None, MULTI_FACE_MSG

    if strict:
        rect = locations[0]
        if (rect.right() - rect.left()) / float(used.shape[1]) < MIN_FACE_FRACTION:
            return None, "Face is too far from the camera. Move closer."
        if _sharpness(used, rect) < MIN_SHARPNESS:
            return None, "Photo is blurry. Hold still and keep the camera steady."

    encodings = face_recognition.face_encodings(used, known_face_locations=locations)
    if not encodings:
        return None, "Could not extract face features. Try better lighting."
    return encodings[0], None


def encrypt_encoding(encoding):
    raw_bytes = encoding.astype(np.float64).tobytes()
    return _fernet.encrypt(raw_bytes)


def decrypt_encoding(blob):
    raw_bytes = _fernet.decrypt(blob)
    return np.frombuffer(raw_bytes, dtype=np.float64)


def _distance(live_encoding, stored_encrypted_blob):
    stored_encoding = decrypt_encoding(stored_encrypted_blob)
    if stored_encoding.shape != live_encoding.shape:
        return 999.0
    return float(face_recognition.face_distance([stored_encoding], live_encoding)[0])


def match(live_encoding, stored_encrypted_blob, tolerance=MATCH_TOLERANCE):
    """Returns (is_match: bool, distance: float)."""
    distance = _distance(live_encoding, stored_encrypted_blob)
    return distance <= tolerance, distance


def find_duplicate(live_encoding, all_encodings):
    """Returns (voter_id, distance) for the CLOSEST existing registration within DUPLICATE_TOLERANCE, else (None, None)."""
    best_voter_id = None
    best_distance = None
    for voter_id, blob in all_encodings:
        distance = _distance(live_encoding, blob)
        if distance <= DUPLICATE_TOLERANCE and (best_distance is None or distance < best_distance):
            best_voter_id, best_distance = voter_id, distance
    return best_voter_id, best_distance


def classify_duplicate(live_encoding, all_encodings, declared_twin):
    """
    Returns (status, matched_voter_id, distance); status is:
      "none"          -- new face, register normally
      "duplicate"     -- same person already registered, reject
      "possible_twin" -- close to an existing voter, registrant declared a twin and
                         distance > HARD_DUPLICATE_TOLERANCE: allow, log for review.
    """
    matched_id, distance = find_duplicate(live_encoding, all_encodings)
    if matched_id is None:
        return "none", None, None
    if declared_twin and distance > HARD_DUPLICATE_TOLERANCE:
        return "possible_twin", matched_id, distance
    return "duplicate", matched_id, distance


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------

def _eye_aspect_ratio(eye_points):
    eye_points = np.array(eye_points)
    p1, p2, p3, p4, p5, p6 = eye_points
    vertical_1 = np.linalg.norm(p2 - p6)
    vertical_2 = np.linalg.norm(p3 - p5)
    horizontal = np.linalg.norm(p1 - p4)
    if horizontal == 0:
        return 0.3
    return (vertical_1 + vertical_2) / (2.0 * horizontal)


def check_liveness(frame_burst_rgb):
    """
    Returns (is_live, user_reason, debug_detail). Dark frames are brightened
    first, otherwise eye landmarks aren't found in dim rooms.
    """
    if len(frame_burst_rgb) < MIN_FRAMES_FOR_BLINK:
        return False, "Not enough frames captured for liveness check.", "insufficient frames captured"

    ear_sequence = []
    for frame in frame_burst_rgb:
        prepared, _ = prepare_image(frame)
        landmarks_list = face_recognition.face_landmarks(prepared)
        if not landmarks_list:
            continue
        landmarks = landmarks_list[0]
        if "left_eye" not in landmarks or "right_eye" not in landmarks:
            continue
        left_ear = _eye_aspect_ratio(landmarks["left_eye"])
        right_ear = _eye_aspect_ratio(landmarks["right_eye"])
        ear_sequence.append((left_ear + right_ear) / 2.0)

    ear_debug = "[" + ", ".join(f"{v:.2f}" for v in ear_sequence) + "]"

    if len(ear_sequence) < MIN_FRAMES_FOR_BLINK:
        return (
            False,
            "Could not consistently detect eyes. Hold still, face the camera and add more light.",
            f"eyes detected in {len(ear_sequence)}/{len(frame_burst_rgb)} frames",
        )

    baseline = max(ear_sequence)
    lowest = min(ear_sequence)
    relative_drop = (baseline - lowest) / baseline if baseline > 0 else 0.0

    if relative_drop >= RELATIVE_DROP_THRESHOLD:
        return True, "Blink detected.", f"EAR values: {ear_debug}, relative drop: {relative_drop:.1%}"

    return (
        False,
        "No blink detected. This may be a static photo. Please blink naturally and retry.",
        f"EAR values: {ear_debug}, relative drop: {relative_drop:.1%} (need >= {RELATIVE_DROP_THRESHOLD:.0%})",
    )