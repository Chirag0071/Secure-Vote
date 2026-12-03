async function postJSON(url, body, timeoutMs = 90000) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      signal: controller.signal,
    });
    let data;
    try {
      data = await res.json();
    } catch (parseErr) {
      return { ok: false, error: `Server returned an unexpected response (status ${res.status}). Please try again.` };
    }
    let error = data.error;
    if (!error && data.detail && data.detail[0] && data.detail[0].msg) {
      error = data.detail[0].msg;           // FastAPI validation error
    }
    return { ok: data.ok === true, data, error };
  } catch (err) {
    if (err.name === 'AbortError') {
      return { ok: false, error: 'This is taking longer than expected (the server may be starting up). Please try again in a moment.' };
    }
    return { ok: false, error: 'Network error -- could not reach the server. Check your connection and try again.' };
  } finally {
    clearTimeout(timeoutId);
  }
}

let _currentStream = null;
let _currentFacingMode = 'user';
let _videoElId = null;

function _stopCurrentStream() {
  if (_currentStream) {
    _currentStream.getTracks().forEach(track => track.stop());
    _currentStream = null;
  }
}

// Ask the camera driver for automatic exposure / white balance / focus. This is
// the biggest low-light win on many webcams and phones. Unsupported
// constraints are silently ignored -- never fatal.
async function _tuneTrack(stream) {
  try {
    const track = stream.getVideoTracks()[0];
    if (!track || !track.getCapabilities) return;
    const caps = track.getCapabilities();
    const advanced = {};
    if (caps.exposureMode && caps.exposureMode.includes('continuous')) advanced.exposureMode = 'continuous';
    if (caps.whiteBalanceMode && caps.whiteBalanceMode.includes('continuous')) advanced.whiteBalanceMode = 'continuous';
    if (caps.focusMode && caps.focusMode.includes('continuous')) advanced.focusMode = 'continuous';
    if (Object.keys(advanced).length) await track.applyConstraints({ advanced: [advanced] });
  } catch (err) {
    // ignore
  }
}

async function _startStream(videoElId, facingMode) {
  const video = document.getElementById(videoElId);
  _stopCurrentStream();
  // { ideal: ... } (not exact) so devices that can't honor the request still return *a* camera.
  // 640x480 (was 480x360): more pixels on the face = better detection in dim light.
  const constraints = {
    video: {
      facingMode: { ideal: facingMode },
      width: { ideal: 640 },
      height: { ideal: 480 },
      frameRate: { ideal: 30 },
    },
    audio: false,
  };
  const stream = await navigator.mediaDevices.getUserMedia(constraints);
  video.srcObject = stream;
  _currentStream = stream;
  _currentFacingMode = facingMode;
  _tuneTrack(stream);
  return new Promise((resolve) => {
    video.onloadedmetadata = () => resolve(stream);
  });
}

async function initCamera(videoElId, switchBtnId) {
  _videoElId = videoElId;
  let stream;
  try {
    stream = await _startStream(videoElId, 'user');
  } catch (err) {
    stream = await _startStream(videoElId, 'environment');
  }

  if (switchBtnId) {
    const btn = document.getElementById(switchBtnId);
    if (btn) {
      try {
        const devices = await navigator.mediaDevices.enumerateDevices();
        const cameraCount = devices.filter(d => d.kind === 'videoinput').length;
        if (cameraCount > 1) {
          btn.style.display = 'inline-block';
          btn.addEventListener('click', async () => {
            const next = _currentFacingMode === 'user' ? 'environment' : 'user';
            btn.disabled = true;
            try {
              await _startStream(_videoElId, next);
            } catch (err) {
              // ignore -- keep previous stream running
            }
            btn.disabled = false;
          });
        }
      } catch (err) {
        // enumerateDevices can fail/be restricted on some browsers -- not fatal.
      }
    }
  }

  return stream;
}

// ---------------------------------------------------------------------------
// Lighting guidance
// ---------------------------------------------------------------------------
const LIGHT_VERY_DARK = 35;   // below this the server cannot recover the image
const LIGHT_DARK = 70;
const LIGHT_BRIGHT = 215;
let _lightState = { level: 'unknown', luma: 0 };

function getLightState() {
  return _lightState;
}

// Samples the live video ~2x a second and shows a hint so the voter fixes
// lighting BEFORE capturing instead of being rejected afterwards.
function startLightMonitor(videoElId, hintElId) {
  const video = document.getElementById(videoElId);
  const hint = document.getElementById(hintElId);
  const probe = document.createElement('canvas');
  probe.width = 64;
  probe.height = 48;
  const ctx = probe.getContext('2d', { willReadFrequently: true });

  const tick = () => {
    try {
      if (video.videoWidth) {
        ctx.drawImage(video, 0, 0, probe.width, probe.height);
        const data = ctx.getImageData(0, 0, probe.width, probe.height).data;
        let sum = 0;
        for (let i = 0; i < data.length; i += 4) {
          sum += 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
        }
        const luma = sum / (data.length / 4);
        let level, text;
        if (luma < LIGHT_VERY_DARK) {
          level = 'bad';  text = 'Too dark. Turn on "Screen light" or move to a brighter place.';
        } else if (luma < LIGHT_DARK) {
          level = 'warn'; text = 'A bit dark. Face a light or turn on "Screen light" for best results.';
        } else if (luma > LIGHT_BRIGHT) {
          level = 'warn'; text = 'Too bright. Move away from direct light / a window behind you.';
        } else {
          level = 'ok';   text = 'Lighting looks good.';
        }
        _lightState = { level, luma };
        if (hint) {
          hint.textContent = text;
          hint.className = 'light-hint ' + level;
        }
      }
    } catch (err) {
      // never break the page over a lighting hint
    }
  };
  tick();
  return setInterval(tick, 600);
}

// "Screen light": turns the whole page white so the screen itself lights the
// face -- the standard trick for front cameras in a dim room.
function toggleFillLight(btnId) {
  const on = document.body.classList.toggle('fill-light');
  const btn = btnId && document.getElementById(btnId);
  if (btn) btn.textContent = on ? 'Screen light: ON' : 'Screen light: OFF';
  return on;
}

// ---------------------------------------------------------------------------
// Capture
// ---------------------------------------------------------------------------

function captureFrame(videoElId, canvasElId) {
  const video = document.getElementById(videoElId);
  const canvas = document.getElementById(canvasElId);
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL('image/jpeg', 0.9);
}

// Captures `count` frames spaced `intervalMs` apart -- liveness burst (voting)
// and sharpest-frame selection (registration).
function captureBurst(videoElId, canvasElId, count, intervalMs) {
  return new Promise((resolve) => {
    const frames = [];
    let taken = 0;
    const tick = () => {
      frames.push(captureFrame(videoElId, canvasElId));
      taken += 1;
      if (taken >= count) {
        resolve(frames);
      } else {
        setTimeout(tick, intervalMs);
      }
    };
    tick();
  });
}