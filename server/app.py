from fastapi import FastAPI, Request, Header, HTTPException, WebSocket, WebSocketDisconnect, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from collections import defaultdict, deque
from dataclasses import dataclass, field
import asyncio, time, os, wave, struct, subprocess, threading, uuid, json, queue, socket, hmac
import shutil

import cv2
import numpy as np

from faces import FaceEngine
from objects import ObjectEngine, relabel_persons_with_faces
from tenants import TenantStore, User, DEFAULT_GROUP_ID
import pqtalkie

app = FastAPI(title="ESP32-S3 Bodycam Gateway")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["Authorization", "X-Api-Token", "Content-Type"],
)
BASE = Path(os.getenv("DATA_DIR", "/data"))
BASE.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).resolve().parent / "static"
TOKEN = os.getenv("BODYCAM_TOKEN", "CHANGE_ME")
# Separate from the device ingest token. Other apps use this to read live A/V.
API_TOKEN = os.getenv("BODYCAM_API_TOKEN", "").strip()


def _parse_device_api_tokens() -> dict[str, str]:
    raw = os.getenv("BODYCAM_API_TOKENS", "").strip()
    if not raw:
        return {}
    try:
        if raw.startswith("{"):
            data = json.loads(raw)
            return {
                str(k).strip(): str(v).strip()
                for k, v in data.items()
                if str(k).strip() and str(v).strip()
            }
    except Exception:
        pass
    out: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        key, val = part.split(":", 1)
        key, val = key.strip(), val.strip()
        if key and val:
            out[key] = val
    return out


DEVICE_API_TOKENS = _parse_device_api_tokens()
SAMPLE_RATE = 16000
# Bodycam mounted horizontally: rotate JPEG so upright (0 / 90 / 180 / 270).
CAMERA_ROTATE = int(os.getenv("CAMERA_ROTATE", "270")) % 360
if CAMERA_ROTATE not in (0, 90, 180, 270):
    CAMERA_ROTATE = 270

latest = {}
latest_ts = {}  # updated ONLY when a real JPEG is stored
last_seen = {}  # any uplink (state / audio / jpeg) — used for "online"
jpeg_rejects: dict[str, int] = defaultdict(int)
# Live PCM in RAM: 125 ms chunks. 40 of them ≈ 5 s of slack so a browser that
# stalls for a moment resumes from real audio instead of finding it overwritten.
audio_live = defaultdict(lambda: deque(maxlen=40))
audio_raw = defaultdict(lambda: deque(maxlen=40))
audio_seq = defaultdict(int)
# Samples actually received per device, so /health can report the effective
# capture rate. A live stream well under SAMPLE_RATE means the device is
# dropping voice, which is invisible in every other measurement.
audio_count: dict[str, int] = defaultdict(int)
audio_since: dict[str, float] = {}
# Same idea for video, in bytes: the two streams share one radio, so the only
# way to judge whether video is starving voice is to know what it actually uses.
video_bytes: dict[str, int] = defaultdict(int)
video_frames: dict[str, int] = defaultdict(int)
_loop_beat = time.monotonic()


def _event_loop_watchdog():
    time.sleep(30)
    while True:
        time.sleep(5)
        if time.monotonic() - _loop_beat > 25:
            print("[watchdog] event loop stuck — exit so Docker restarts", flush=True)
            os._exit(1)


# Signaling stays on TCP 7890. Media is UDP 50300. A missing piece is
# asked for once (same idea as WebRTC NACK) instead of freezing the last JPEG.
UDP_MEDIA_PORT = int(os.getenv("BODYCAM_UDP_PORT", "50300"))
# Optional copy of an already-reassembled frame into the LiveKit bridge.
# Empty disables it. A down bridge must not affect the dashboard or the HT.
LIVEKIT_INGEST = os.getenv("LIVEKIT_INGEST", "").strip()
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "bodycam").strip()
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "").strip()
LIVEKIT_PUBLIC_URL = os.getenv("LIVEKIT_PUBLIC_URL", "ws://45.250.101.17:7891").strip()
_lk_q: queue.Queue = queue.Queue(maxsize=32)
_lk_frame = defaultdict(int)
_lk_seq = 0


def livekit_submit(kind: int, device: str, data: bytes):
    """Hand a finished JPEG or PCM chunk to the bridge. Never blocks the ingest path."""
    if not LIVEKIT_INGEST or not device or not data or len(data) > 64000:
        return
    item = (kind, device, bytes(data))
    try:
        _lk_q.put_nowait(item)
    except queue.Full:
        try:
            _lk_q.get_nowait()
        except queue.Empty:
            pass
        try:
            _lk_q.put_nowait(item)
        except queue.Full:
            pass


def _lk_packets(kind: int, device: str, payload: bytes) -> list[bytes]:
    global _lk_seq
    chunk = 1000
    n = (len(payload) + chunk - 1) // chunk
    if n < 1 or n > 8:
        return []
    _lk_frame[device] = (_lk_frame[device] + 1) & 0xFFFF
    frame = _lk_frame[device]
    now_ms = int(time.time() * 1000) & 0xFFFFFFFF
    dev = device.encode("ascii", "ignore")[:16]
    tok = TOKEN.encode("ascii", "ignore")[:12]
    out = []
    for i in range(n):
        part = payload[i * chunk : (i + 1) * chunk]
        pkt = bytearray(48 + len(part))
        pkt[0:4] = b"BCRT"
        pkt[4] = 1
        pkt[5] = kind & 0xFF
        pkt[6] = 1 if i + 1 == n else 0
        pkt[7] = n
        struct.pack_into("<H", pkt, 8, _lk_seq & 0xFFFF)
        struct.pack_into("<I", pkt, 10, now_ms)
        struct.pack_into("<H", pkt, 14, frame)
        struct.pack_into("<H", pkt, 16, len(part))
        pkt[18] = i
        pkt[20 : 20 + len(dev)] = dev
        pkt[36 : 36 + len(tok)] = tok
        pkt[48:] = part
        _lk_seq = (_lk_seq + 1) & 0xFFFF
        out.append(bytes(pkt))
    return out


def _livekit_loop():
    if not LIVEKIT_INGEST:
        return
    host, _, port_s = LIVEKIT_INGEST.rpartition(":")
    try:
        port = int(port_s)
    except ValueError:
        print(f"[livekit] bad LIVEKIT_INGEST {LIVEKIT_INGEST}", flush=True)
        return
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    logged = False
    last_err = 0.0
    while True:
        kind, device, payload = _lk_q.get()
        try:
            addr = (host, port)
            for pkt in _lk_packets(kind, device, payload):
                sock.sendto(pkt, addr)
            if not logged:
                logged = True
                print(f"[livekit] forwarding to {host}:{port}", flush=True)
        except Exception as e:
            logged = False
            now = time.time()
            if now - last_err > 5:
                last_err = now
                print(f"[livekit] forward {device}: {e}", flush=True)
            time.sleep(0.5)


def _b64url(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def livekit_viewer_token(identity: str, room: str) -> str:
    import hmac
    import hashlib
    now = int(time.time())
    header = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    payload = {
        "iss": LIVEKIT_API_KEY,
        "sub": identity,
        "name": identity,
        "nbf": now - 10,
        "exp": now + 6 * 3600,
        "video": {
            "roomJoin": True,
            "room": room,
            "canPublish": False,
            "canSubscribe": True,
            "canPublishData": False,
        },
    }
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(LIVEKIT_API_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest()
    return f"{header}.{body}.{_b64url(sig)}"


threading.Thread(target=_livekit_loop, name="livekit-forward", daemon=True).start()
_UDP_HDR = 38
_UDP_NACK_AFTER = 0.13
_UDP_HOLD = 0.45
_udp_parts: dict[tuple, dict] = {}
_udp_done: dict[tuple, float] = {}
_udp_frames = 0
_udp_nacks = 0
_udp_logged = False


def _udp_finish(kind: int, device: str, blob: bytes):
    global _udp_frames
    if kind == 1 and len(blob) > 128:
        accept_jpeg(device, blob, None, "video")
        _udp_frames += 1
    elif kind == 2 and len(blob) >= 2:
        enqueue_pcm(device, blob)
    _udp_touch_radio(device)
    if _udp_frames and _udp_frames % 100 == 0:
        print(f"[udp] frames={_udp_frames} device={device}", flush=True)


def _udp_mark_done(device: str, kind: int, seq: int):
    now = time.monotonic()
    _udp_done[(device, kind, seq)] = now
    if len(_udp_done) > 240:
        for key, at in list(_udp_done.items()):
            if now - at > 2.0:
                _udp_done.pop(key, None)


def _udp_repair(sock: socket.socket):
    global _udp_nacks
    now = time.monotonic()
    for key, slot in list(_udp_parts.items()):
        age = now - slot["t0"]
        missing = [i for i in range(slot["n"]) if i not in slot["parts"]]
        if (
            missing
            and slot.get("addr")
            and slot["nacks"] < 2
            and age >= _UDP_NACK_AFTER
            and now - slot["nack_at"] >= 0.12
        ):
            pkt = b"BCN1" + bytes([1, missing[0]]) + int(slot["seq"]).to_bytes(2, "little")
            try:
                sock.sendto(pkt, slot["addr"])
                slot["nacks"] += 1
                slot["nack_at"] = now
                _udp_nacks += 1
                if _udp_nacks <= 8 or _udp_nacks % 50 == 0:
                    print(
                        f"[udp] nack {key[0]} seq={slot['seq']} idx={missing[0]}",
                        flush=True,
                    )
            except OSError:
                pass
        if age > _UDP_HOLD:
            _udp_parts.pop(key, None)


def _on_udp_media(data: bytes, addr):
    global _udp_logged
    if len(data) < _UDP_HDR or data[:4] != b"BCU1":
        return
    kind = data[4]
    nchunks = data[5]
    idx = data[6]
    seq = int.from_bytes(data[8:10], "little")
    plen = int.from_bytes(data[10:12], "little")
    device = data[12:28].split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
    token = data[28:38].split(b"\x00", 1)[0].decode("ascii", "ignore")
    if token != TOKEN or not device or nchunks == 0 or idx >= nchunks:
        return
    if 38 + plen > len(data):
        return
    payload = data[38 : 38 + plen]
    if not _udp_logged:
        _udp_logged = True
        print(f"[udp] media from {addr[0]}:{addr[1]} device={device}", flush=True)
    now = time.monotonic()
    done_key = (device, kind, seq)
    if done_key in _udp_done:
        return
    if len(_udp_parts) > 48:
        _udp_parts.clear()
    if nchunks == 1:
        _udp_mark_done(device, kind, seq)
        _udp_finish(kind, device, payload)
        return
    key = (device, kind, seq)
    slot = _udp_parts.get(key)
    if slot is None or slot["n"] != nchunks:
        slot = {
            "t0": now,
            "n": nchunks,
            "seq": seq,
            "parts": {},
            "addr": addr,
            "nacks": 0,
            "nack_at": 0.0,
        }
        _udp_parts[key] = slot
    slot["addr"] = addr
    slot["parts"][idx] = payload
    if len(slot["parts"]) != nchunks:
        return
    try:
        blob = b"".join(slot["parts"][i] for i in range(nchunks))
    except KeyError:
        _udp_parts.pop(key, None)
        return
    _udp_parts.pop(key, None)
    _udp_mark_done(device, kind, seq)
    _udp_finish(kind, device, blob)


_udp_standby_at: dict[str, float] = {}


def _udp_touch_radio(device: str):
    now = time.monotonic()
    if now - _udp_standby_at.get(device, 0.0) < 5.0:
        return
    _udp_standby_at[device] = now
    try:
        pqtalkie.ensure_standby(device)
    except Exception as e:
        print(f"[udp] standby {device}: {e}", flush=True)


_BCRT_HDR = 48
_bcrt_asm: dict[tuple, dict] = {}


def _bcrt_newer(a: int, b: int) -> bool:
    return 0 < ((a - b) & 0xFFFF) < 0x8000


def _on_bcrt(data: bytes, addr, sock: socket.socket):
    if len(data) < _BCRT_HDR or data[4] != 1:
        return
    tok = data[36:48].split(b"\x00", 1)[0].decode("ascii", "ignore")
    if tok != TOKEN:
        return
    kind = data[5]
    nchunks = data[7]
    frame = int.from_bytes(data[14:16], "little")
    plen = int.from_bytes(data[16:18], "little")
    idx = data[18]
    device = data[20:36].split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
    if (
        not device
        or nchunks < 1
        or nchunks > 8
        or idx >= nchunks
        or _BCRT_HDR + plen > len(data)
    ):
        return
    payload = data[_BCRT_HDR : _BCRT_HDR + plen]
    if kind == 3:
        _udp_touch_radio(device)
        reply = bytearray(_BCRT_HDR + 1)
        reply[0:4] = b"BCRT"
        reply[4] = 1
        reply[5] = 4
        reply[6] = 1
        reply[7] = 1
        reply[16] = 1
        try:
            sock.sendto(reply, addr)
        except OSError:
            pass
        return
    if kind == 2:
        # Mic for the dashboard and the HT still arrives on /ws/audio.
        return
    if kind != 1:
        return
    now = time.monotonic()
    for key in list(_bcrt_asm):
        if key[0] != device:
            continue
        old = _bcrt_asm[key]
        if _bcrt_newer(frame, key[1]) or now - old["t"] > 0.12:
            _bcrt_asm.pop(key, None)
    slot = _bcrt_asm.get((device, frame))
    if slot is None or slot["n"] != nchunks:
        slot = {"n": nchunks, "t": now, "parts": {}}
        _bcrt_asm[(device, frame)] = slot
    slot["parts"][idx] = payload
    if len(slot["parts"]) != nchunks or any(i not in slot["parts"] for i in range(nchunks)):
        return
    blob = b"".join(slot["parts"][i] for i in range(nchunks))
    _bcrt_asm.pop((device, frame), None)
    _udp_finish(1, device, blob)


def _udp_thread():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", UDP_MEDIA_PORT))
    except OSError as e:
        print(f"[udp] bind {UDP_MEDIA_PORT} failed: {e} — HT stays on TCP", flush=True)
        sock.close()
        return
    sock.settimeout(0.02)
    print(f"[udp] listening 0.0.0.0:{UDP_MEDIA_PORT}", flush=True)
    while True:
        try:
            data, addr = sock.recvfrom(8192)
            if len(data) >= 4 and data[:4] == b"BCRT":
                _on_bcrt(data, addr, sock)
            else:
                _on_udp_media(data, addr)
        except socket.timeout:
            pass
        except Exception as e:
            print(f"[udp] {e}", flush=True)
            time.sleep(0.2)
            continue
        try:
            _udp_repair(sock)
        except Exception as e:
            print(f"[udp] nack {e}", flush=True)


def _start_udp_media():
    threading.Thread(target=_udp_thread, name="udp-media", daemon=True).start()


async def _arm_watchdog():
    async def beat():
        global _loop_beat
        while True:
            _loop_beat = time.monotonic()
            await asyncio.sleep(1)

    asyncio.create_task(beat())
    threading.Thread(target=_event_loop_watchdog, name="watchdog", daemon=True).start()
    _start_udp_media()


ingest_q: queue.Queue = queue.Queue(maxsize=int(os.getenv("INGEST_Q_MAX", "1024")))
audio_q: queue.Queue = queue.Queue(maxsize=int(os.getenv("AUDIO_Q_MAX", "2048")))
# 20-cam scene: more workers for record/AI decode path (20 × 15 fps ≈ 300 decode/s).
INGEST_WORKERS = int(os.getenv("INGEST_WORKERS", "12"))
lock = threading.RLock()
face_engine: FaceEngine | None = None
object_engine: ObjectEngine | None = None
tenant_store: TenantStore | None = None
device_state: dict[str, dict] = {}
TENANT_SECRET = os.getenv("TENANT_SECRET", TOKEN or "bodycam-tenant-secret")
TENANT_ADMIN_USER = os.getenv("TENANT_ADMIN_USER", "admin")
TENANT_ADMIN_PASSWORD = os.getenv("TENANT_ADMIN_PASSWORD", "admin123")
TENANT_AUTH_REQUIRED = os.getenv("TENANT_AUTH_REQUIRED", "1").strip() not in ("0", "false", "False")
# device_id -> active /ws/device WebSocket. Used to push server-side events
# (currently peer-SOS broadcasts) back to every connected bodycam without
# routing through the dashboard.
device_sockets: dict[str, WebSocket] = {}
_sockets_lock = threading.RLock()


async def _broadcast_peer_sos(from_device: str, on: bool, quiet: bool = False):
    """Push a peer-SOS event to every connected bodycam. Runs on the main
    event loop, so callers running from FastAPI threadpool must use
    asyncio.run_coroutine_threadsafe to schedule it.
    quiet=True is the keepalive repeat while SOS stays on, so the siren
    does not time out on the other units.
    """
    payload = json.dumps({"type": "sos", "from": from_device, "on": bool(on)})
    with _sockets_lock:
        targets = [
            (dev, ws) for dev, ws in device_sockets.items()
            if dev != from_device
        ]
    for dev, ws in targets:
        try:
            await ws.send_text(payload)
            if not quiet:
                print(f"[peer-sos] {from_device}->{dev} on={on}", flush=True)
        except Exception as e:
            print(f"[peer-sos] send to {dev} failed: {e}", flush=True)
ONLINE_TTL = float(os.getenv("ONLINE_TTL", "12"))
video_window_start = time.time()
video_window_frames: dict[str, int] = defaultdict(int)
# 10-user scene: target_fps/live_fps were 20/12 — that floor meant viewers
# never saw more than 12 fps even when the device was pumping 30. Floor matches
# the OV5640 720p ceiling so the WS/MJPEG sender isn't artificially throttled.
TARGET_FPS = int(os.getenv("TARGET_FPS", "30"))
LIVE_FPS = int(os.getenv("LIVE_FPS", "30"))
LIVE_MAX_SIDE = 640
# Frames above this are record-HD. Viewers get a downscaled copy, not the original.
LIVE_PREVIEW_MAX = 48 * 1024
FACE_INTERVAL_SEC = float(os.getenv("FACE_INTERVAL_SEC", "0.75"))
OBJECT_INTERVAL_SEC = float(os.getenv("OBJECT_INTERVAL_SEC", "1.25"))
# Capacity guide for this gateway + single CPU ai-service (YOLOv8n + InsightFace).
# Full Face+YOLO stays strong around 6; stream fleet target is 20.
AI_STRONG_CAMS = int(os.getenv("AI_STRONG_CAMS", "6"))
AI_MAX_CAMS = int(os.getenv("AI_MAX_CAMS", "20"))
AI_FACE_FOCUS_CAMS = int(os.getenv("AI_FACE_FOCUS_CAMS", "12"))
MAX_RECORDINGS_PER_DEVICE = 80
last_face_submit: dict[str, float] = defaultdict(float)
last_object_submit: dict[str, float] = defaultdict(float)
_ai_throttle_cache: dict = {"t": 0.0, "online": 0, "profile": {}}
WS_IDLE_SEC = 45.0
# Headroom for ~20 simultaneous MJPEG viewers + recordings.
MJPEG_MAX = int(os.getenv("MJPEG_MAX", "48"))
_mjpeg_live = 0
_mjpeg_gate = threading.Lock()


def ingest_loop():
    while True:
        item = ingest_q.get()
        device, data, rec_path, do_face = item[:4]
        preview = bool(item[4]) if len(item) > 4 else False
        do_object = bool(item[5]) if len(item) > 5 else False
        try:
            process_frame_work(device, data, rec_path, do_face, preview, do_object)
        except Exception as e:
            print(f"[frame] ingest error: {e}", flush=True)


def audio_loop():
    """PCM voice-chain off the asyncio loop — multi-cam must not stall WS accept."""
    while True:
        device, data, sid, mode = audio_q.get()
        try:
            append_pcm(device, data, sid, mode)
        except Exception as e:
            print(f"[audio] ingest error: {e}", flush=True)


def enqueue_pcm(
    device: str,
    data: bytes,
    session_id: str | None = None,
    session_mode: str | None = None,
):
    livekit_submit(2, device, data)
    item = (device, data, session_id, session_mode)
    try:
        audio_q.put_nowait(item)
    except queue.Full:
        try:
            audio_q.get_nowait()
        except queue.Empty:
            pass
        try:
            audio_q.put_nowait(item)
        except queue.Full:
            pass


def _safe_standby(device: str):
    try:
        pqtalkie.ensure_standby(device)
    except Exception as e:
        print(f"[ptt] standby {device}: {e}", flush=True)


async def _ws_until_close(websocket: WebSocket):
    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
    except Exception:
        return


async def _ws_send_until_close(websocket: WebSocket, sender):
    send_task = asyncio.create_task(sender())
    watch_task = asyncio.create_task(_ws_until_close(websocket))
    try:
        await asyncio.wait(
            {send_task, watch_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        send_task.cancel()
        watch_task.cancel()
        for t in (send_task, watch_task):
            try:
                await t
            except Exception:
                pass


def _encode_jpg(img, quality: int) -> bytes | None:
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return buf.tobytes() if ok else None


def _rotate_bgr(img, deg: int):
    deg = deg % 360
    if deg == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def _scale_fit(img, max_side: int):
    """Shrink so the long edge is max_side. Never crop; keep aspect ratio."""
    h, w = img.shape[:2]
    long_side = max(h, w)
    if long_side <= max_side:
        return img
    scale = max_side / float(long_side)
    nw = max(2, int(round(w * scale)) & ~1)
    nh = max(2, int(round(h * scale)) & ~1)
    return cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)


def rotate_jpeg(data: bytes, deg: int = CAMERA_ROTATE) -> bytes:
    """Rotate JPEG in-place for mount orientation. Returns original on failure."""
    deg = deg % 360
    if deg == 0 or not data:
        return data
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return data
    img = _rotate_bgr(img, deg)
    return _encode_jpg(img, 78) or data


_nv_clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))


def nightvision_bgr(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    boosted = _nv_clahe.apply(gray)
    nv = np.zeros_like(img)
    nv[:, :, 1] = boosted
    nv[:, :, 0] = (boosted.astype(np.uint16) * 40 // 255).astype(np.uint8)
    return nv


def nightvision_jpeg(data: bytes) -> bytes:
    """Boost dark frames (CLAHE) and tint green — night-scene visibility."""
    if not data:
        return data
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return data
    return _encode_jpg(nightvision_bgr(img), 70) or data


@dataclass
class Session:
    session_id: str
    device: str
    mode: str  # audio | video
    started: float = field(default_factory=time.time)
    ended: float | None = None
    pcm: bytearray = field(default_factory=bytearray)
    frame_count: int = 0
    frames_dir: Path | None = None
    max_pcm_bytes: int = SAMPLE_RATE * 2 * 60 * 10  # 10 min mono s16le
    max_frames: int = TARGET_FPS * 60 * 8  # ~8 min @ target fps on disk


# Active + finished metadata (finished keep file path)
sessions: dict[str, Session] = {}
device_active: dict[str, str] = {}  # device -> session_id
recordings_index: list[dict] = []


def persist_recordings_index():
    idx_path = BASE / "recordings.json"
    idx_path.write_text(json.dumps(recordings_index, indent=2))


def trim_recordings_index():
    by_dev: dict[str, list] = defaultdict(list)
    for r in recordings_index:
        by_dev[str(r.get("device") or "_")].append(r)
    out: list[dict] = []
    for items in by_dev.values():
        items.sort(key=lambda r: float(r.get("ended") or r.get("started") or 0), reverse=True)
        out.extend(items[:MAX_RECORDINGS_PER_DEVICE])
    out.sort(key=lambda r: float(r.get("ended") or r.get("started") or 0), reverse=True)
    recordings_index[:] = out


def recover_recordings_from_disk():
    """Rebuild missing index rows from per-device recording folders."""
    def rel_data(p: Path) -> str:
        return str(p.relative_to(BASE)).replace("\\", "/")

    by_sid: dict[str, dict] = {}
    for item in recordings_index:
        sid = item.get("session_id")
        if sid:
            by_sid[str(sid)] = item
    for rec_dir in BASE.glob("*/recordings"):
        if not rec_dir.is_dir():
            continue
        device = rec_dir.parent.name
        grouped: dict[str, dict] = {}
        for f in rec_dir.iterdir():
            if not f.is_file():
                continue
            suf = f.suffix.lower()
            if suf not in (".mp4", ".m4a", ".wav", ".jpg", ".jpeg"):
                continue
            grouped.setdefault(f.stem, {})[suf] = f
        for sid, parts in grouped.items():
            item = by_sid.get(sid)
            if not item:
                src = parts.get(".mp4") or parts.get(".m4a") or parts.get(".wav")
                if not src:
                    continue
                st = src.stat()
                item = {
                    "session_id": sid,
                    "device": device,
                    "mode": "video" if ".mp4" in parts else "audio",
                    "started": st.st_mtime,
                    "ended": st.st_mtime,
                    "duration_sec": 0,
                    "pcm_bytes": 0,
                    "frames": 0,
                    "wav": None,
                    "m4a": None,
                    "mp4": None,
                    "thumb": None,
                }
                by_sid[sid] = item
            if ".mp4" in parts:
                item["mp4"] = rel_data(parts[".mp4"])
                item["mode"] = "video"
            if ".m4a" in parts:
                item["m4a"] = rel_data(parts[".m4a"])
            if ".wav" in parts:
                item["wav"] = rel_data(parts[".wav"])
            thumb = parts.get(".jpg") or parts.get(".jpeg")
            if thumb:
                item["thumb"] = rel_data(thumb)
            if not item.get("device"):
                item["device"] = device
    recordings_index[:] = sorted(
        by_sid.values(),
        key=lambda r: float(r.get("ended") or r.get("started") or 0),
        reverse=True,
    )
    trim_recordings_index()


def recording_thumb_file(item: dict) -> Path | None:
    sid = str(item.get("session_id") or "").replace("/", "_")
    device = item.get("device")
    if not sid or not device:
        return None
    return BASE / device / "recordings" / f"{sid}.jpg"


def attach_existing_thumb(item: dict) -> str | None:
    rel = item.get("thumb")
    if rel:
        p = BASE / rel
        if p.is_file() and p.stat().st_size > 32:
            return str(p.relative_to(BASE)).replace("\\", "/")
    p = recording_thumb_file(item)
    if p and p.is_file() and p.stat().st_size > 32:
        rel = str(p.relative_to(BASE)).replace("\\", "/")
        item["thumb"] = rel
        return rel
    return None


def extract_thumb_from_mp4(item: dict) -> str | None:
    got = attach_existing_thumb(item)
    if got:
        return got
    mp4_rel = item.get("mp4")
    dest = recording_thumb_file(item)
    if not mp4_rel or not dest:
        return None
    mp4 = BASE / mp4_rel
    if not mp4.is_file():
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dur = float(item.get("duration_sec") or 1.0)
    ss = max(0.0, min(2.0, dur * 0.15))
    try:
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{ss:.3f}",
                "-i", str(mp4),
                "-frames:v", "1",
                "-q:v", "4",
                str(dest),
            ],
            check=False,
            timeout=30,
            capture_output=True,
            text=True,
        )
        if r.returncode == 0 and dest.is_file() and dest.stat().st_size > 32:
            rel = str(dest.relative_to(BASE)).replace("\\", "/")
            item["thumb"] = rel
            persist_recordings_index()
            return rel
    except Exception as e:
        print(f"[thumb] extract fail: {e}", flush=True)
    return None


def device_token_ok(device: str | None, token: str | None) -> bool:
    """ESP ingest auth: shared BODYCAM_TOKEN or per-device BODYCAM_API_TOKENS.

    IMPORTANT: presence of a per-device API token must NOT reject the shared
    firmware token. HTTP already accepted both; /ws/device used to require
    only the per-device value and silently dropped live JPEG/audio.
    """
    device = (device or "").strip()
    token = (token or "").strip()
    if not device or not token:
        return False
    if TOKEN and hmac.compare_digest(token, TOKEN):
        return True
    expected = DEVICE_API_TOKENS.get(device)
    if expected and hmac.compare_digest(token, expected):
        return True
    return False


def auth(device, token):
    if not device_token_ok(device, token):
        raise HTTPException(401, "unauthorized")


def _bearer(authorization: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _tenant_token(
    authorization: str | None = None,
    x_tenant_token: str | None = None,
    access_token: str | None = None,
) -> str:
    return (access_token or x_tenant_token or _bearer(authorization) or "").strip()


def current_user(
    authorization: str | None = None,
    x_tenant_token: str | None = None,
    access_token: str | None = None,
    required: bool | None = None,
) -> User | None:
    """Resolve dashboard user from bearer/tenant token."""
    need = TENANT_AUTH_REQUIRED if required is None else required
    if tenant_store is None:
        if need:
            raise HTTPException(503, "tenant store not ready")
        return None
    token = _tenant_token(authorization, x_tenant_token, access_token)
    user = tenant_store.user_from_token(token) if token else None
    if need and user is None:
        raise HTTPException(401, "login required")
    return user


def require_device_access(user: User | None, device: str) -> None:
    if user is None or tenant_store is None:
        return
    device = (device or "").strip()
    if not device:
        raise HTTPException(400, "device required")
    tenant_store.ensure_device(device)
    if not tenant_store.can_access_device(user, device):
        raise HTTPException(403, "device not in your group")


def objects_overlay_for(device: str) -> dict:
    """YOLO overlay with person boxes renamed to registered face identities."""
    if not object_engine:
        return {"enabled": False, "bboxes": [], "scores": [], "labels": [], "priority": [], "frame": [0, 0]}
    ov = object_engine.live_overlay(device)
    if face_engine:
        ov = relabel_persons_with_faces(ov, face_engine.live_overlay(device))
    return ov


def _incoming_api_token(
    token: str | None = None,
    x_api_token: str | None = None,
    authorization: str | None = None,
) -> str:
    return (token or x_api_token or _bearer(authorization) or "").strip()


def resolve_api_scope(token: str, device: str | None = None) -> str:
    """Return 'all' or a device id. External apps only — never the ESP ingest token."""
    token = (token or "").strip()
    if not token:
        raise HTTPException(401, "missing api token")
    if API_TOKEN and token == API_TOKEN:
        return "all"
    bound = next((d for d, t in DEVICE_API_TOKENS.items() if t == token), None)
    if not bound:
        raise HTTPException(401, "unauthorized")
    if device and device != bound:
        raise HTTPException(403, "token not valid for this device")
    return bound


def ext_unit(scope: str, device: str | None) -> str:
    if scope != "all":
        return scope
    unit = (device or "").strip()
    if not unit:
        raise HTTPException(400, "device required")
    return unit


def write_wav(path: Path, pcm: bytes, rate: int = SAMPLE_RATE):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def encode_m4a(pcm: bytes, dest: Path) -> str | None:
    """Mux s16le mono PCM to AAC M4A so browsers can play/download audio recs."""
    if not pcm or len(pcm) < 256:
        return None
    tmp = dest.with_suffix(".pcm")
    try:
        tmp.write_bytes(pcm)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-i", str(tmp),
            "-c:a", "aac", "-b:a", "96k", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-movflags", "+faststart",
            str(dest),
        ]
        r = subprocess.run(cmd, check=False, timeout=60, capture_output=True, text=True)
        if r.returncode == 0 and dest.is_file() and dest.stat().st_size > 64:
            return str(dest.relative_to(BASE)).replace("\\", "/")
        print(f"[m4a] fail {dest.name}: {(r.stderr or r.stdout or r.returncode)}", flush=True)
    except Exception as e:
        print(f"[m4a] exception {dest.name}: {e}", flush=True)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
    return None


def finalize_session(sess: Session) -> dict:
    """Flush in-memory session to disk (WAV / M4A and optional MP4)."""
    if sess.ended is not None:
        for item in recordings_index:
            if item.get("session_id") == sess.session_id:
                return item
        return {
            "session_id": sess.session_id,
            "device": sess.device,
            "mode": sess.mode,
            "ended": sess.ended,
            "wav": None,
            "m4a": None,
            "mp4": None,
        }
    sess.ended = time.time()
    out_dir = BASE / sess.device / "recordings"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = sess.session_id.replace("/", "_")
    pcm = bytes(sess.pcm) if sess.pcm else b""
    wall = max(0.01, (sess.ended or time.time()) - sess.started)
    pcm_dur = len(pcm) / (SAMPLE_RATE * 2.0) if pcm else 0.0
    duration = pcm_dur if sess.mode == "audio" and pcm_dur > 0.05 else wall
    meta = {
        "session_id": sess.session_id,
        "device": sess.device,
        "mode": sess.mode,
        "started": sess.started,
        "ended": sess.ended,
        "duration_sec": round(duration, 2),
        "pcm_bytes": len(pcm),
        "frames": sess.frame_count,
        "wav": None,
        "m4a": None,
        "mp4": None,
        "thumb": None,
    }

    wav_path = out_dir / f"{safe}.wav"
    write_wav(wav_path, pcm if pcm else b"\x00\x00")
    meta["wav"] = str(wav_path.relative_to(BASE)).replace("\\", "/")
    m4a_rel = encode_m4a(pcm, out_dir / f"{safe}.m4a")
    if m4a_rel:
        meta["m4a"] = m4a_rel

    thumb_path = out_dir / f"{safe}.jpg"

    def _copy_mid_frame():
        if not sess.frames_dir or not sess.frames_dir.is_dir():
            return False
        frames = sorted(sess.frames_dir.glob("*.jpg"))
        if not frames:
            return False
        src = frames[min(len(frames) // 2, len(frames) - 1)]
        try:
            shutil.copyfile(src, thumb_path)
            return thumb_path.is_file() and thumb_path.stat().st_size > 32
        except Exception as e:
            print(f"[thumb] copy fail {safe}: {e}", flush=True)
            return False

    def _thumb_from_mp4(mp4_file: Path):
        if not mp4_file.is_file():
            return False
        ss = max(0.0, min(2.0, duration * 0.15))
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{ss:.3f}",
            "-i", str(mp4_file),
            "-frames:v", "1",
            "-q:v", "4",
            str(thumb_path),
        ]
        try:
            r = subprocess.run(cmd, check=False, timeout=30, capture_output=True, text=True)
            return r.returncode == 0 and thumb_path.is_file() and thumb_path.stat().st_size > 32
        except Exception as e:
            print(f"[thumb] ffmpeg fail {safe}: {e}", flush=True)
            return False

    if sess.mode == "video":
        _copy_mid_frame()

    if sess.mode == "video" and sess.frames_dir and sess.frame_count:
        pcm_path = out_dir / f"{safe}.pcm"
        need = int(duration * SAMPLE_RATE * 2)
        pcm_mux = bytes(sess.pcm)
        if len(pcm_mux) < need:
            pcm_mux += b"\x00" * (need - len(pcm_mux))
        pcm_path.write_bytes(pcm_mux if pcm_mux else b"\x00\x00")
        mp4_path = out_dir / f"{safe}.mp4"
        fps = max(5.0, min(30.0, sess.frame_count / duration))
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-fflags", "+genpts",
            "-f", "image2",
            "-framerate", f"{fps:.4f}",
            "-start_number", "0",
            "-i", str(sess.frames_dir / "%06d.jpg"),
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-i", str(pcm_path),
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-profile:v", "baseline",
            "-level", "3.1",
            "-c:a", "aac",
            "-b:a", "96k",
            "-ar", "16000",
            "-ac", "1",
            "-t", f"{duration:.3f}",
            "-movflags", "+faststart",
            str(mp4_path),
        ]
        try:
            r = subprocess.run(cmd, check=False, timeout=180, capture_output=True, text=True)
            if r.returncode == 0 and mp4_path.is_file() and mp4_path.stat().st_size > 64:
                meta["mp4"] = str(mp4_path.relative_to(BASE)).replace("\\", "/")
            else:
                meta["mp4_error"] = (r.stderr or r.stdout or f"ffmpeg exit {r.returncode}")[-800:]
                print(f"[mux] fail {safe}: {meta['mp4_error']}", flush=True)
        except Exception as e:
            meta["mp4_error"] = str(e)
            print(f"[mux] exception {safe}: {e}", flush=True)
        try:
            pcm_path.unlink(missing_ok=True)
        except Exception:
            pass
        if not (thumb_path.is_file() and thumb_path.stat().st_size > 32) and mp4_path.is_file():
            _thumb_from_mp4(mp4_path)
        try:
            shutil.rmtree(sess.frames_dir, ignore_errors=True)
        except Exception:
            pass

    if thumb_path.is_file() and thumb_path.stat().st_size > 32:
        meta["thumb"] = str(thumb_path.relative_to(BASE)).replace("\\", "/")

    sess.pcm = bytearray()
    sess.frame_count = 0
    sess.frames_dir = None
    recordings_index[:] = [r for r in recordings_index if r.get("session_id") != sess.session_id]
    recordings_index.insert(0, meta)
    trim_recordings_index()
    persist_recordings_index()
    return meta


def touch_device(device: str):
    """Mark device as seen. Does NOT imply a live JPEG exists."""
    last_seen[device] = time.time()


def online_ids() -> list[str]:
    now = time.time()
    ids = set()
    for d, t in last_seen.items():
        if now - t <= ONLINE_TTL:
            ids.add(d)
    for d, t in latest_ts.items():
        if now - t <= ONLINE_TTL:
            ids.add(d)
    for d, st in device_state.items():
        if now - float(st.get("ts") or 0) <= ONLINE_TTL:
            ids.add(d)
    return sorted(ids)


def enrich_visual_state(device: str, st: dict | None = None) -> dict:
    """If fresh JPEG frames exist, keep dashboard visual live.

    ESP state posts can lag or default to stream/visual=false while the cam is
    already pushing frames (and audio). Without this, the UI blacks out video
    even though /ws/live has frames and /ws/liveaudio plays fine.
    """
    out = dict(st or {})
    ts = float(latest_ts.get(device) or 0.0)
    age = (time.time() - ts) if ts else 1e9
    jpeg = latest.get(device)
    has_frame = bool(jpeg) and age <= max(5.0, float(ONLINE_TTL))
    out["has_frame"] = has_frame
    out["jpeg_bytes"] = len(jpeg) if jpeg else 0
    out["jpeg_rejects"] = int(jpeg_rejects.get(device) or 0)
    if has_frame:
        out["stream"] = True
        out["visual"] = True
        out["frame_age"] = round(age, 2)
    else:
        # Keep ESP-reported stream/visual as-is; only clear frame_age noise.
        if ts:
            out["frame_age"] = round(age, 2)
        else:
            out["frame_age"] = None
    return out


def _session_active(sid: str | None) -> Session | None:
    if not sid:
        return None
    sess = sessions.get(sid)
    if sess and sess.ended is None:
        return sess
    return None


def ensure_record_session(device: str, session_id: str | None, mode: str | None) -> Session | None:
    """Keep PCM even if session/start HTTP is late. Prefer the UI/device active session."""
    sess = _session_active(device_active.get(device))
    if sess:
        return sess
    if not session_id:
        return None
    sess = _session_active(session_id)
    if sess:
        device_active[device] = session_id
        return sess
    if session_id in sessions:
        return None
    mode = (mode or "audio").lower()
    if mode not in ("audio", "video"):
        mode = "audio"
    sess = Session(session_id=session_id, device=device, mode=mode)
    if mode == "video":
        frames_dir = BASE / device / "recordings" / f"{session_id.replace('/', '_')}_frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        sess.frames_dir = frames_dir
    sessions[session_id] = sess
    device_active[device] = session_id
    return sess


class VoiceChain:
    """Outdoor bodycam voice: cut wind rumble, keep speech, duck noise.

    Hard-zero + OPEN_RMS=1000 swallowed quiet speech and chopped words.
    Outdoor running needs the opposite: a ~100 Hz high-pass, a low open
    threshold, hang between syllables, and a floor duck (not digital mute).
    """

    BLOCK = 320
    OPEN_RMS = 220.0
    HANG_BLOCKS = 12  # 240 ms covers gaps between words
    TARGET = 4800.0
    HP_R = 0.961  # ~100 Hz at 16 kHz
    CEILING = 26000.0
    NOISE_DUCK = 0.12

    def __init__(self, rate: int = SAMPLE_RATE):
        self.pending = np.zeros(0, dtype=np.float32)
        self.hp_x = 0.0
        self.hp_y = 0.0
        self.peak = 0.0
        self.hang = 0
        self.gate = 1.0
        self.gain = 2.2
        self.duck = 1.0
        self.speech = 0.0
        self.floor = 80.0

    def process(self, pcm: bytes) -> bytes:
        if not pcm or len(pcm) < 4:
            return pcm
        x = np.frombuffer(pcm, dtype="<i2")
        if x.size == 0:
            return pcm
        y = self._hpf(x.astype(np.float32))
        if self.pending.size:
            y = np.concatenate((self.pending, y))
        full = (y.size // self.BLOCK) * self.BLOCK
        self.pending = y[full:].copy()
        if full == 0:
            return b""
        out = np.empty(full, dtype=np.float32)
        for i in range(0, full, self.BLOCK):
            out[i : i + self.BLOCK] = self._gate(y[i : i + self.BLOCK])
        return np.clip(out, -self.CEILING, self.CEILING).astype("<i2").tobytes()

    def _hpf(self, x: np.ndarray) -> np.ndarray:
        # First-order DC blocker. Keep state across packets.
        x = np.asarray(x, dtype=np.float32)
        y = np.empty_like(x)
        px = float(self.hp_x)
        py = float(self.hp_y)
        r = float(self.HP_R)
        # Local bindings — still O(n) but much cheaper than attribute hits per sample.
        for i in range(x.size):
            v = float(x[i])
            ny = v - px + r * py
            y[i] = ny
            px = v
            py = ny
        self.hp_x = px
        self.hp_y = py
        return y

    def _gate(self, y: np.ndarray) -> np.ndarray:
        n = y.size
        rms = float(np.sqrt(np.mean(y * y))) + 1e-6
        if rms < self.floor:
            self.floor += (rms - self.floor) * 0.18
        else:
            self.floor += (rms - self.floor) * 0.012
        self.floor = max(40.0, min(self.floor, 900.0))

        if rms > self.peak:
            self.peak = rms
        else:
            self.peak *= 0.96

        open_at = max(self.OPEN_RMS, self.floor * 2.4)
        is_speech = rms >= open_at
        if is_speech:
            self.hang = self.HANG_BLOCKS
            self.speech = rms
            want = 1.0
            want_g = min(5.5, max(1.6, self.TARGET / rms))
        elif self.hang > 0:
            self.hang -= 1
            want = 1.0
            want_g = self.gain
        else:
            want = self.NOISE_DUCK
            want_g = 1.3

        alpha = 0.55 if want > self.gate else 0.22
        gate_n = self.gate + (want - self.gate) * alpha
        self.gain += (want_g - self.gain) * 0.08
        self.duck = gate_n
        ramp = np.linspace(self.gate, gate_n, n, dtype=np.float32)
        self.gate = gate_n
        return y * ramp * self.gain


class GapFiller:
    """Replace audio the device never sent with a smooth continuation.

    The mic captures 16 kHz but only ~73 % of it reaches us, so two packets in
    a row are usually *not* adjacent audio. Splicing them end to end puts a
    step discontinuity every 320 samples, and a train of steps at the 50 Hz
    packet rate is a harmonic comb — 2350 Hz, 4700 Hz, 7050 Hz are all exact
    multiples of 50. That comb is the whine, and no filter can remove it
    because it is not something the microphone heard: it is the seam.

    Filling the hole instead keeps the stream aligned to real time, which also
    stops the browser's jitter buffer from starving permanently and coasting
    toward silence between bursts.
    """

    MIN_GAP = 0.150
    MAX_FILL = 0.150  # never manufacture more than this in one go
    RESYNC = 0.500  # clock this far ahead means a stall, not a gap
    TAIL = 160  # 10 ms of history to repeat from
    TILE_MAX = 0.060  # never repeat for longer than this, even in speech
    SPEECH_SNR = 2.5  # tail this far above the floor counts as speech
    FLOOR_WINDOW = 100  # packets, ≈ 2 s of minimum statistics
    SMOOTH = 4  # moving-average taps applied to the fill noise

    def __init__(self, rate: int = SAMPLE_RATE):
        self.rate = rate
        self.clock: float | None = None
        self.tail = np.zeros(self.TAIL, dtype=np.float32)
        self.rng = np.random.default_rng(7)
        self.smooth_k = np.ones(self.SMOOTH, dtype=np.float32) / self.SMOOTH
        self.recent: deque = deque(maxlen=self.FLOOR_WINDOW)
        self.floor = 50.0
        self.filled = 0
        self.received = 0

    def feed(self, pcm: bytes, now: float) -> bytes:
        """Pass the packet through.

        This class used to invent up to 150 ms of audio whenever a packet
        arrived a little late. After a sentence the tail is still speech, so
        that invention was a pitched tail — the ngiung that started the moment
        talking stopped. The device now sends 125 ms packets under its send
        cap, so the 20 ms-era holes this was written for are gone.
        """
        x = np.frombuffer(pcm, dtype="<i2")
        if x.size == 0:
            return pcm
        self.received += x.size
        return pcm

    def _extrapolate(self, n: int) -> np.ndarray:
        """Fill a hole with decaying room noise, never a repeated waveform.

        Tiling the last 10 ms was tried because codecs do it through speech.
        After a sentence the tail *is* speech, so the next hole became a
        pitched buzz at the talker's formant — the hum that only appeared
        after speaking. Noise at the room-floor level cannot do that.
        """
        rms = float(np.sqrt(np.mean(self.tail * self.tail)))
        if rms > self.floor * self.SPEECH_SNR:
            rms = self.floor
        noise = self.rng.standard_normal(n + self.SMOOTH - 1).astype(np.float32)
        fill = np.convolve(noise, self.smooth_k, mode="valid")[:n]
        cur = float(np.sqrt(np.mean(fill * fill))) or 1.0
        fill = (fill * (rms / cur)).astype(np.float32)
        fill *= np.linspace(1.0, 0.45, n, dtype=np.float32)
        k = min(32, n)
        if k > 1:
            w = np.linspace(0.0, 1.0, k, dtype=np.float32)
            fill[:k] = fill[:k] * w + float(self.tail[-1]) * (1.0 - w)
        return fill

    def _remember(self, x: np.ndarray):
        if x.size >= self.TAIL:
            self.tail = x[-self.TAIL :].astype(np.float32).copy()
        else:
            self.tail = np.concatenate((self.tail[x.size :], x.astype(np.float32)))
        # Minimum statistics, same reasoning as the voice chain: room noise is
        # continuous and speech is not, so the quietest packet in the last ~2 s
        # is the floor. Needed here only to tell speech from silence.
        self.recent.append(float(np.sqrt(np.mean(x.astype(np.float32) ** 2))))
        quiet = min(self.recent)
        self.floor += (quiet - self.floor) * (0.5 if quiet < self.floor else 0.05)
        if self.floor < 4.0:
            self.floor = 4.0


_voice_chains: dict[str, VoiceChain] = {}
_gap_fillers: dict[str, GapFiller] = {}


def clean_pcm(device: str, data: bytes) -> bytes:
    chain = _voice_chains.get(device)
    if chain is None:
        chain = VoiceChain()
        _voice_chains[device] = chain
    return chain.process(data)


def append_pcm(device: str, data: bytes, session_id: str | None, session_mode: str | None = None):
    now = time.time()
    got = len(data) // 2
    filler = _gap_fillers.get(device)
    if filler is None:
        filler = GapFiller()
        _gap_fillers[device] = filler
    # Conceal what never arrived before anything else looks at the stream, so
    # the voice chain and the browser both see continuous, real-time audio.
    raw = filler.feed(data, now)
    data = clean_pcm(device, raw)
    with lock:
        touch_device(device)
        audio_since.setdefault(device, now)
        audio_count[device] += got
        audio_seq[device] += 1
        audio_live[device].append((audio_seq[device], data))
        # Untouched mic samples, for telling "the mic picked this up" apart from
        # "the voice chain produced this" when diagnosing a noise complaint.
        audio_raw[device].append((audio_seq[device], raw))
        sess = ensure_record_session(device, session_id, session_mode)
        if sess and len(sess.pcm) < sess.max_pcm_bytes:
            remain = sess.max_pcm_bytes - len(sess.pcm)
            sess.pcm.extend(data[:remain])
    pqtalkie.feed_device_pcm(device, data)


def store_live_frame(device: str, data: bytes) -> float:
    """Hot path: publish the device JPEG untouched. No decode, no re-encode.

    The browser rotates with a canvas transform, so live latency is pure network.
    """
    now = time.time()
    with lock:
        latest[device] = data
        latest_ts[device] = now
        last_seen[device] = now
        audio_since.setdefault(device, now)
        video_bytes[device] += len(data)
        video_frames[device] += 1
        video_window_frames[device] += 1
    return now


def _ai_queue_pressure() -> float:
    """Scale factor from ingest backlog (1.0 = normal)."""
    try:
        q = ingest_q.qsize()
    except Exception:
        q = 0
    if q >= 256:
        return 2.5
    if q >= 128:
        return 2.0
    if q >= 64:
        return 1.5
    if q >= 32:
        return 1.2
    return 1.0


def ai_throttle_profile(online: int | None = None) -> dict:
    """Auto-throttle Face/YOLO cadence from online bodycam count + queue pressure.

    Strong full-AI target: AI_STRONG_CAMS (default 6).
    Stream fleet target: AI_MAX_CAMS (default 20).
    Above strong count, YOLO only on cams with a fresh dashboard watch heartbeat.
    Above AI_FACE_FOCUS_CAMS, face also sheds to focused cams.
    """
    n = int(online if online is not None else len(online_ids()))
    n = max(0, n)
    pressure = _ai_queue_pressure()
    if n <= 2:
        tier = "light"
        face_iv, obj_iv = 0.55, 0.90
    elif n <= AI_STRONG_CAMS:
        tier = "normal"
        face_iv, obj_iv = 0.85, 1.40
    elif n <= 10:
        tier = "heavy"
        face_iv, obj_iv = 1.40, 2.40
    elif n <= 15:
        tier = "max"
        face_iv, obj_iv = 2.20, 4.00
    elif n <= AI_MAX_CAMS:
        tier = "fleet20"
        face_iv, obj_iv = 3.00, 5.50
    else:
        tier = "overload"
        face_iv, obj_iv = 4.00, 8.00

    face_iv = max(FACE_INTERVAL_SEC * 0.7, face_iv) * pressure
    obj_iv = max(OBJECT_INTERVAL_SEC * 0.7, obj_iv) * pressure
    yolo_focus_only = n > AI_STRONG_CAMS
    face_focus_only = n > AI_FACE_FOCUS_CAMS
    profile = {
        "online": n,
        "tier": tier,
        "pressure": round(pressure, 2),
        "face_interval_sec": round(face_iv, 3),
        "object_interval_sec": round(obj_iv, 3),
        "yolo_focus_only": yolo_focus_only,
        "face_focus_only": face_focus_only,
        "strong_cams": AI_STRONG_CAMS,
        "face_focus_cams": AI_FACE_FOCUS_CAMS,
        "max_cams": AI_MAX_CAMS,
        "ingest_q": ingest_q.qsize(),
        "note": (
            f"Full Face+YOLO kuat sampai ~{AI_STRONG_CAMS} unit; "
            f"stream armada sampai {AI_MAX_CAMS}. "
            + ("YOLO fokus kamera aktif. " if yolo_focus_only else "YOLO di semua watched. ")
            + ("Face fokus kamera aktif." if face_focus_only else "Face di semua watched.")
        ),
    }
    _ai_throttle_cache["t"] = time.time()
    _ai_throttle_cache["online"] = n
    _ai_throttle_cache["profile"] = profile
    return profile


def _watch_focus_ok(engine, device: str, focus_only: bool) -> bool:
    """If focus_only, require a fresh dashboard watch heartbeat."""
    if engine is None:
        return False
    if not engine.watching(device):
        return False
    if not focus_only:
        return True
    with engine._lock:
        ts = engine._watch.get(device)
    if ts is None or ts <= 0:
        return False
    return (time.time() - float(ts)) <= engine.watch_sec


def _object_focus_ok(device: str, profile: dict) -> bool:
    """When overloaded, YOLO only on cams with a fresh dashboard watch heartbeat."""
    return _watch_focus_ok(object_engine, device, bool(profile.get("yolo_focus_only")))


def _face_focus_ok(device: str, profile: dict) -> bool:
    """Above ~12 cams, face detection sheds to the focused live camera."""
    return _watch_focus_ok(face_engine, device, bool(profile.get("face_focus_only")))


def _face_due(device: str, now: float) -> bool:
    """Decide if a face pass is due for this device (auto-throttled)."""
    if face_engine is None:
        return False
    profile = ai_throttle_profile()
    if not _face_focus_ok(device, profile):
        return False
    interval = float(profile["face_interval_sec"])
    if (now - last_face_submit[device]) < interval:
        return False
    last_face_submit[device] = now
    return True


def _object_due(device: str, now: float) -> bool:
    """Schedule YOLO object detection with auto-throttle / focus shedding."""
    if object_engine is None:
        return False
    profile = ai_throttle_profile()
    if not _object_focus_ok(device, profile):
        return False
    interval = float(profile["object_interval_sec"])
    if (now - last_object_submit[device]) < interval:
        return False
    last_object_submit[device] = now
    return True


def enqueue_frame(item: tuple):
    try:
        ingest_q.put_nowait(item)
    except queue.Full:
        try:
            ingest_q.get_nowait()
        except queue.Empty:
            pass
        try:
            ingest_q.put_nowait(item)
        except queue.Full:
            pass


def accept_jpeg(device: str, data: bytes, session_id: str | None, session_mode: str | None):
    """LD frames go straight to viewers. HD record frames are preview-scaled off-loop."""
    # A torn piece still starts with FFD8 and the browser paints a color strip.
    if len(data) < 128 or data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
        jpeg_rejects[device] += 1
        if jpeg_rejects[device] <= 5 or jpeg_rejects[device] % 50 == 0:
            head = data[:4].hex() if data else "-"
            tail = data[-4:].hex() if data and len(data) >= 4 else "-"
            print(
                f"[frame] reject {device} len={len(data)} head={head} tail={tail} "
                f"n={jpeg_rejects[device]}",
                flush=True,
            )
        touch_device(device)
        return
    livekit_submit(1, device, data)
    now = time.time()
    heavy = len(data) > LIVE_PREVIEW_MAX
    # Always publish something immediately so /ws/live and latest.jpg never go
    # blank while the preview worker is busy decoding a large frame.
    store_live_frame(device, data)
    rec_path, do_face, do_object = claim_frame_work(device, now, session_id, session_mode)
    if heavy or rec_path is not None or do_face or do_object:
        enqueue_frame((device, data, rec_path, do_face, heavy, do_object))


def claim_frame_work(device: str, now: float, session_id: str | None, session_mode: str | None):
    """Decide whether this frame needs CPU (recording / face / YOLO detect)."""
    rec_path = None
    need_mkdir = None
    with lock:
        sess = ensure_record_session(device, session_id, session_mode or "video")
        if sess and sess.mode == "video" and sess.frame_count < sess.max_frames:
            if not sess.frames_dir:
                frames_dir = BASE / device / "recordings" / f"{sess.session_id.replace('/', '_')}_frames"
                sess.frames_dir = frames_dir
                need_mkdir = frames_dir
            rec_path = sess.frames_dir / f"{sess.frame_count:06d}.jpg"
            sess.frame_count += 1
        do_face = _face_due(device, now)
        do_object = _object_due(device, now)
    if need_mkdir is not None:
        try:
            need_mkdir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"[frame] mkdir {need_mkdir}: {e}", flush=True)
            rec_path = None
    return rec_path, do_face, do_object


def process_frame_work(
    device: str,
    data: bytes,
    rec_path,
    do_face: bool,
    preview: bool = False,
    do_object: bool = False,
):
    """Cold path: recording, face/YOLO check, or HD→LD preview. Never on the event loop."""
    if rec_path is None and not do_face and not do_object and not preview:
        return
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return
    if preview:
        small = _encode_jpg(_scale_fit(img, LIVE_MAX_SIDE), 62)
        if small:
            store_live_frame(device, small)
    if CAMERA_ROTATE:
        img = _rotate_bgr(img, CAMERA_ROTATE)
    if rec_path is not None:
        rec_bytes = _encode_jpg(img, 88)
        if rec_bytes:
            rec_path.write_bytes(rec_bytes)
    need_ai = (do_face and face_engine is not None) or (do_object and object_engine is not None)
    if need_ai:
        small = _encode_jpg(_scale_fit(img, LIVE_MAX_SIDE), 68)
        if small:
            if do_face and face_engine is not None:
                face_engine.submit(device, small)
            if do_object and object_engine is not None:
                object_engine.submit(device, small)


def append_frame(device: str, data: bytes, session_id: str | None, session_mode: str | None = None):
    accept_jpeg(device, data, session_id, session_mode)


@app.on_event("startup")
def load_index():
    global face_engine, object_engine, tenant_store
    idx = BASE / "recordings.json"
    if idx.exists():
        try:
            recordings_index[:] = json.loads(idx.read_text())
        except Exception:
            pass
    try:
        recover_recordings_from_disk()
        persist_recordings_index()
    except Exception as e:
        print(f"[recordings] recover: {e}", flush=True)
    tenant_store = TenantStore(BASE, TENANT_SECRET)
    seed = [f"bodycam-{i:02d}" for i in range(1, 21)]
    seed += [f"stress-{i:02d}" for i in range(0, 20)]
    tenant_store.bootstrap(
        admin_user=TENANT_ADMIN_USER,
        admin_password=TENANT_ADMIN_PASSWORD,
        seed_devices=seed,
    )
    face_engine = FaceEngine(BASE)
    object_engine = ObjectEngine()
    for i in range(INGEST_WORKERS):
        threading.Thread(target=ingest_loop, name=f"frame-ingest-{i}", daemon=True).start()
    threading.Thread(target=audio_loop, name="audio-ingest", daemon=True).start()
    print(f"[face] engine ready · frame workers={INGEST_WORKERS} · audio worker=1", flush=True)
    print("[objects] YOLO engine ready", flush=True)
    print(
        f"[tenant] auth={'on' if TENANT_AUTH_REQUIRED else 'off'} "
        f"groups={len(tenant_store.groups)} users={len(tenant_store.users)} "
        f"devices={len(tenant_store.devices)}",
        flush=True,
    )
    if API_TOKEN or DEVICE_API_TOKENS:
        print("[api] external live API enabled at /api/v1/ext", flush=True)
    else:
        print("[api] BODYCAM_API_TOKEN not set — /api/v1/ext is closed", flush=True)
    print(f"[ptt] PQTALKIE {pqtalkie.PQTALKIE_URL}", flush=True)
    pqtalkie.warm_default()


@app.on_event("startup")
async def arm_watchdog():
    await _arm_watchdog()


@app.get("/health")
def health():
    global video_window_start, video_window_frames
    with lock:
        active = {
            d: sessions[s].mode
            for d, s in device_active.items()
            if s in sessions and sessions[s].ended is None
        }
        states = dict(device_state)
        devices = online_ids()
        now = time.time()
        audio_hz = {
            d: round(audio_count[d] / max(now - t, 1e-3), 1)
            for d, t in audio_since.items()
        }
        video_kbps = {
            d: round(video_bytes[d] * 8 / 1000.0 / max(now - t, 1e-3), 1)
            for d, t in audio_since.items()
            if video_bytes[d]
        }
        # Lifetime average (can look low after idle gaps between stress runs).
        video_fps = {
            d: round(video_frames[d] / max(now - t, 1e-3), 1)
            for d, t in audio_since.items()
            if video_frames[d]
        }
        # Recent FPS since last health window (~2s+) — trustworthy under stress.
        win_elapsed = max(0.001, now - video_window_start)
        video_fps_recent = {
            d: round(c / win_elapsed, 1)
            for d, c in list(video_window_frames.items())
            if c
        }
        if win_elapsed >= 2.0:
            video_window_frames = defaultdict(int)
            video_window_start = now
        ages = {d: round(now - t, 2) for d, t in latest_ts.items() if latest.get(d)}
        seen_ages = {d: round(now - t, 2) for d, t in last_seen.items()}
        jpeg_n = {d: len(b) for d, b in latest.items() if b}
        rejects = dict(jpeg_rejects)
    faces_n = len(face_engine.captures) if face_engine else 0
    objects_n = len(object_engine.list_detections(None)) if object_engine else 0
    radios = pqtalkie.status()
    for d, st in list(states.items()):
        copy = enrich_visual_state(d, st)
        r = radios.get(d) or {}
        copy["radio"] = bool(r.get("ready"))
        copy["radio_tx"] = bool(r.get("tx"))
        copy["radio_err"] = r.get("error") or ""
        copy["radio_ch"] = r.get("channelId")
        copy["radio_label"] = r.get("label") or ""
        copy["radio_token"] = bool(r.get("has_token"))
        copy["radio_rx_chunks"] = int(r.get("rx_chunks") or 0)
        copy["radio_rx_bytes"] = int(r.get("rx_bytes") or 0)
        copy["radio_rx_age_ms"] = r.get("rx_age_ms")
        copy["radio_tx_chunks"] = int(r.get("tx_chunks") or 0)
        copy["sos_err"] = r.get("sos_err") or ""
        states[d] = copy
    # Devices with frames but no ESP state post yet still need visual flags.
    for d in devices:
        if d not in states:
            states[d] = enrich_visual_state(d, {"device": d})
    return {
        "ok": True,
        "devices": devices,
        "active_sessions": active,
        "device_state": states,
        "recordings": len(recordings_index),
        "faces": faces_n,
        "objects": objects_n,
        "yolo": bool(object_engine and object_engine.ai_url),
        "ai_throttle": ai_throttle_profile(len(devices)),
        "online_count": len(devices),
        "camera_rotate": CAMERA_ROTATE,
        "pqtalkie_url": pqtalkie.PQTALKIE_URL,
        "target_fps": TARGET_FPS,
        "live_fps": LIVE_FPS,
        "last_frame_age": ages,
        "last_seen_age": seen_ages,
        "jpeg_bytes": jpeg_n,
        "jpeg_rejects": rejects,
        # Should sit at SAMPLE_RATE. Anything less is voice never captured.
        "audio_rate_hz": audio_hz,
        "audio_rate_target": SAMPLE_RATE,
        "video_kbps": video_kbps,
        "video_fps_actual": video_fps,
        "video_fps_recent": video_fps_recent,
        # Cumulative, so a caller can difference two polls. The averages above
        # are since-connect and get meaningless once the device idles.
        "counters": {
            "t": now,
            "audio_samples": dict(audio_count),
            "video_bytes": dict(video_bytes),
            "video_frames": dict(video_frames),
            # How much of the outgoing stream had to be invented.
            "audio_filled": {d: f.filled for d, f in _gap_fillers.items()},
            "audio_received": {d: f.received for d, f in _gap_fillers.items()},
        },
    }


@app.post("/api/v1/auth/login")
async def auth_login(req: Request):
    if tenant_store is None:
        raise HTTPException(503, "tenant store not ready")
    body = await req.json()
    username = str(body.get("username") or "")
    password = str(body.get("password") or "")
    user = tenant_store.authenticate(username, password)
    if not user:
        raise HTTPException(401, "invalid username or password")
    token = tenant_store.issue_token(user)
    return {
        "ok": True,
        "token": token,
        "user": tenant_store.public_user(user),
        "groups": tenant_store.list_groups_for_user(user),
    }


@app.get("/api/v1/auth/me")
def auth_me(
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    return {
        "ok": True,
        "user": tenant_store.public_user(user),
        "groups": tenant_store.list_groups_for_user(user),
    }


@app.get("/api/v1/tenants/groups")
def tenant_groups(
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    return {"ok": True, "items": tenant_store.list_groups_for_user(user)}


@app.post("/api/v1/tenants/groups")
async def tenant_create_group(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if user.role != "superadmin":
        raise HTTPException(403, "superadmin only")
    body = await req.json()
    try:
        group = tenant_store.create_group(str(body.get("id") or ""), str(body.get("name") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "group": group.__dict__}


@app.post("/api/v1/tenants/groups/provision")
async def tenant_provision_group(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Superadmin wizard: create group + N users + assign bodycam slots."""
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if user.role != "superadmin":
        raise HTTPException(403, "superadmin only")
    body = await req.json()
    device_ids = body.get("device_ids") or []
    if isinstance(device_ids, str):
        device_ids = [x.strip() for x in device_ids.replace(",", " ").split() if x.strip()]
    try:
        result = tenant_store.provision_group(
            group_id=str(body.get("id") or ""),
            name=str(body.get("name") or ""),
            user_count=int(body.get("user_count") or 0),
            device_count=int(body.get("device_count") or 0),
            device_ids=list(device_ids),
            username_prefix=str(body.get("username_prefix") or "") or None,
        )
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e)) from e
    return {
        "ok": True,
        **result,
        "bodycam_ingest_token": TOKEN,
        "bodycam_token_hint": (
            "Semua ESP pakai token ingest yang sama (BODYCAM_TOKEN). "
            "Isi Device ID berbeda per unit (bodycam-01, bodycam-02, ...)."
        ),
    }


@app.get("/api/v1/tenants/users")
def tenant_list_users(
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if user.role not in ("admin", "superadmin"):
        raise HTTPException(403, "admin only")
    return {"ok": True, "items": tenant_store.list_users_for_actor(user)}


@app.get("/api/v1/tenants/devices")
def tenant_devices(
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    return {"ok": True, "items": tenant_store.list_devices_for_user(user)}


@app.put("/api/v1/tenants/devices/{device_id}")
async def tenant_assign_device(
    device_id: str,
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if user.role != "superadmin":
        raise HTTPException(403, "superadmin only")
    body = await req.json()
    group_id = str(body.get("group_id") or "").strip()
    label = body.get("label")
    try:
        binding = tenant_store.set_device_group(
            device_id, group_id, None if label is None else str(label)
        )
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "device": binding.__dict__}


@app.post("/api/v1/tenants/users")
async def tenant_create_user(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if user.role != "superadmin":
        raise HTTPException(403, "superadmin only")
    body = await req.json()
    group_ids = [str(g) for g in (body.get("group_ids") or [])]
    role = str(body.get("role") or "operator")
    if role == "superadmin":
        raise HTTPException(403, "cannot create another superadmin here")
    try:
        created = tenant_store.create_user(
            str(body.get("username") or ""),
            str(body.get("password") or ""),
            role,
            group_ids,
        )
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "user": tenant_store.public_user(created)}


@app.get("/api/v1/ops/status")
def ops_status(
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
    group_id: str | None = None,
):
    """Authenticated dashboard status — devices filtered by tenant group."""
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    raw = health()
    allowed_groups = tenant_store.group_ids_for_user(user)
    if group_id:
        if user.role != "superadmin" and group_id not in allowed_groups:
            raise HTTPException(403, "group not allowed")
        focus_groups = {group_id}
    else:
        focus_groups = allowed_groups

    for did in list(raw.get("devices") or []) + list((raw.get("device_state") or {}).keys()):
        tenant_store.ensure_device(did)
    devices = [
        did
        for did in (raw.get("devices") or [])
        if tenant_store.device_group(did) in focus_groups
    ]

    state = {}
    for did, st in (raw.get("device_state") or {}).items():
        if tenant_store.device_group(did) in focus_groups:
            state[did] = st
    ages = {
        did: age
        for did, age in (raw.get("last_frame_age") or {}).items()
        if tenant_store.device_group(did) in focus_groups
    }
    recent = {
        did: fps
        for did, fps in (raw.get("video_fps_recent") or {}).items()
        if tenant_store.device_group(did) in focus_groups
    }
    return {
        "ok": True,
        "user": tenant_store.public_user(user),
        "groups": tenant_store.list_groups_for_user(user),
        "active_group_id": group_id,
        "devices": devices,
        "device_state": state,
        "last_frame_age": ages,
        "video_fps_recent": recent,
        "ai_throttle": raw.get("ai_throttle"),
        "yolo": raw.get("yolo"),
        "camera_rotate": raw.get("camera_rotate"),
        "active_sessions": {
            did: mode
            for did, mode in (raw.get("active_sessions") or {}).items()
            if tenant_store.device_group(did) in focus_groups
        },
    }


@app.post("/api/v1/device/state")
async def post_device_state(
    req: Request,
    x_device_id: str = Header(None),
    x_token: str = Header(None),
):
    """ESP reports stream/audio/video button state for dashboard sync."""
    auth(x_device_id, x_token)
    if tenant_store is not None and x_device_id:
        tenant_store.ensure_device(x_device_id)
    body = {}
    try:
        body = await req.json()
    except Exception:
        pass
    with lock:
        prev = device_state.get(x_device_id) or {}
        lat = body.get("lat")
        lon = body.get("lon")
        last_lat = lat if lat is not None else prev.get("last_lat")
        last_lon = lon if lon is not None else prev.get("last_lon")
        device_state[x_device_id] = {
            "stream": bool(body.get("stream")),
            "audio": bool(body.get("audio")),
            "video": bool(body.get("video")),
            "visual": bool(body.get("visual", body.get("stream") or body.get("video"))),
            "nightvision": bool(body.get("nightvision")),
            "ptt": bool(body.get("ptt")),
            "sos": bool(body.get("sos")),
            "rssi": body.get("rssi"),
            "ip": body.get("ip"),
            "gps": bool(body.get("gps")),
            "gps_on": bool(body.get("gps_on", True)),
            "gps_rx": bool(body.get("gps_rx")),
            "lat": lat,
            "lon": lon,
            "last_lat": last_lat,
            "last_lon": last_lon,
            "alt": body.get("alt"),
            "spd": body.get("spd"),
            "crs": body.get("crs"),
            "sats": body.get("sats"),
            "gps_age_ms": body.get("gps_age_ms"),
            "radio": False,
            "ts": time.time(),
        }
        touch_device(x_device_id)
    sos_now = bool(body.get("sos"))
    sos_was = False
    with lock:
        if x_device_id in device_state:
            sos_was = bool(device_state[x_device_id].get("sos"))
    try:
        pqtalkie.ensure_standby(x_device_id)
        pqtalkie.set_device_tx(x_device_id, bool(body.get("ptt")))
        pqtalkie.set_device_sos(x_device_id, sos_now)
        if body.get("lat") is not None and body.get("lon") is not None:
            pqtalkie.set_device_location(x_device_id, body.get("lat"), body.get("lon"))
        tok = (body.get("ptt_token") or "").strip()
        if tok:
            pqtalkie.set_device_token(x_device_id, tok)
        radio_ready = bool((pqtalkie.status(x_device_id) or {}).get("ready"))
        with lock:
            if x_device_id in device_state:
                device_state[x_device_id]["radio"] = radio_ready
    except Exception as e:
        print(f"[ptt] state hook {x_device_id}: {e}", flush=True)
    # Peer-SOS: one message on the edge, then a quiet repeat on every state
    # post while SOS stays on. Peers use that repeat to keep the siren going.
    edge = sos_now != sos_was
    if (edge or sos_now) and device_sockets:
        if edge:
            print(f"[peer-sos] edge {x_device_id} {sos_was}->{sos_now} "
                  f"targets={len(device_sockets)-1}", flush=True)
        try:
            loop = asyncio.get_running_loop()
            asyncio.run_coroutine_threadsafe(
                _broadcast_peer_sos(x_device_id, sos_now, quiet=not edge), loop
            )
        except RuntimeError:
            # No running loop (rare): skip broadcast.
            pass
    elif edge:
        print(f"[peer-sos] edge {x_device_id} {sos_was}->{sos_now} "
              f"no connected bodycams", flush=True)
    return {"ok": True, "device": x_device_id, "state": device_state[x_device_id]}


@app.get("/api/v1/device/state")
def get_device_state(
    device: str = "bodycam-01",
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    with lock:
        st = device_state.get(device)
    radio = pqtalkie.status(device) or {}
    if not st:
        base = enrich_visual_state(
            device,
            {
                "stream": False,
                "audio": False,
                "video": False,
                "visual": False,
                "nightvision": False,
                "ptt": False,
                "sos": False,
                "gps": False,
                "gps_rx": False,
                "lat": None,
                "lon": None,
            },
        )
        return {
            **base,
            "radio": bool(radio.get("ready")),
            "radio_tx": bool(radio.get("tx")),
            "radio_err": radio.get("error") or "",
            "radio_ch": radio.get("channelId"),
            "radio_label": radio.get("label") or "",
            "radio_token": bool(radio.get("has_token")),
            "device": device,
            "ptt_radio": radio,
        }
    enriched = enrich_visual_state(device, st)
    return {
        **enriched,
        "device": device,
        "radio": bool(radio.get("ready")),
        "radio_tx": bool(radio.get("tx")),
        "radio_err": radio.get("error") or "",
        "radio_ch": radio.get("channelId"),
        "radio_label": radio.get("label") or "",
        "radio_token": bool(radio.get("has_token")),
        "ptt_radio": radio,
    }


@app.post("/api/v1/ptt-token")
async def set_ptt_token(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Save the PQTALKIE kiosk token from the radio web for this bodycam."""
    user = current_user(authorization, x_tenant_token, required=True)
    body = await req.json()
    device = (body.get("device") or "").strip()
    token = (body.get("token") or "").strip()
    if not device:
        raise HTTPException(400, "device required")
    require_device_access(user, device)
    pqtalkie.set_device_token(device, token)
    return {"ok": True, "device": device, "ptt_radio": pqtalkie.status(device)}


@app.get("/api/v1/ptt")
def get_ptt(device: str | None = None):
    return {"ok": True, "ptt": pqtalkie.status(device)}


@app.post("/api/v1/frame")
async def frame(
    req: Request,
    x_device_id: str = Header(None),
    x_token: str = Header(None),
    x_session_id: str = Header(None),
    x_session_mode: str = Header(None),
):
    # Compatibility fallback. New firmware uses /ws/device instead.
    auth(x_device_id, x_token)
    data = await req.body()
    accept_jpeg(x_device_id, data, x_session_id, x_session_mode)
    return {"ok": True, "bytes": len(data), "transport": "http-fallback"}


@app.post("/api/v1/audio")
async def audio(
    req: Request,
    x_device_id: str = Header(None),
    x_token: str = Header(None),
    x_session_id: str = Header(None),
    x_session_mode: str = Header(None),
):
    auth(x_device_id, x_token)
    data = await req.body()
    enqueue_pcm(x_device_id, data, x_session_id, x_session_mode)
    return {"ok": True, "bytes": len(data)}


@app.post("/api/v1/session/start")
async def session_start(
    req: Request,
    x_device_id: str = Header(None),
    x_token: str = Header(None),
    x_session_id: str = Header(None),
):
    auth(x_device_id, x_token)
    body = {}
    try:
        body = await req.json()
    except Exception:
        pass
    mode = (body.get("mode") or "audio").lower()
    if mode not in ("audio", "video"):
        raise HTTPException(400, "mode must be audio|video")
    sid = body.get("session_id") or x_session_id or f"{x_device_id}-{mode}-{uuid.uuid4().hex[:8]}"
    with lock:
        existing = sessions.get(sid)
        if existing and existing.ended is None:
            existing.mode = mode
            if mode == "video" and not existing.frames_dir:
                frames_dir = BASE / x_device_id / "recordings" / f"{sid.replace('/', '_')}_frames"
                frames_dir.mkdir(parents=True, exist_ok=True)
                existing.frames_dir = frames_dir
            device_active[x_device_id] = sid
            return {"ok": True, "session_id": sid, "mode": mode}
        old = device_active.get(x_device_id)
        if old and old != sid and old in sessions and sessions[old].ended is None:
            finalize_session(sessions[old])
        sess = Session(session_id=sid, device=x_device_id, mode=mode)
        if mode == "video":
            frames_dir = BASE / x_device_id / "recordings" / f"{sid.replace('/', '_')}_frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            sess.frames_dir = frames_dir
        sessions[sid] = sess
        device_active[x_device_id] = sid
    return {"ok": True, "session_id": sid, "mode": mode}


@app.post("/api/v1/session/stop")
async def session_stop(
    req: Request,
    x_device_id: str = Header(None),
    x_token: str = Header(None),
    x_session_id: str = Header(None),
):
    auth(x_device_id, x_token)
    body = {}
    try:
        body = await req.json()
    except Exception:
        pass
    sid = body.get("session_id") or x_session_id or device_active.get(x_device_id)
    if not sid or sid not in sessions:
        return {"ok": False, "error": "no session"}
    with lock:
        meta = finalize_session(sessions[sid])
        if device_active.get(x_device_id) == sid:
            device_active.pop(x_device_id, None)
    return {"ok": True, "recording": meta}


@app.post("/api/v1/record/start")
async def ui_record_start(
    device: str = "bodycam-01",
    mode: str = "audio",
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Start in-memory recording from UI for a live device (no device token)."""
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    mode = mode.lower()
    if mode not in ("audio", "video"):
        raise HTTPException(400, "mode must be audio|video")
    sid = f"{device}-ui-{mode}-{uuid.uuid4().hex[:8]}"
    with lock:
        old = device_active.get(device)
        if old and old in sessions and sessions[old].ended is None:
            finalize_session(sessions[old])
        sess = Session(session_id=sid, device=device, mode=mode)
        if mode == "video":
            frames_dir = BASE / device / "recordings" / f"{sid.replace('/', '_')}_frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            sess.frames_dir = frames_dir
        sessions[sid] = sess
        device_active[device] = sid
    return {"ok": True, "session_id": sid, "mode": mode}


@app.post("/api/v1/record/stop")
async def ui_record_stop(
    device: str = "bodycam-01",
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    with lock:
        sid = device_active.get(device)
        if not sid or sid not in sessions:
            return {"ok": False, "error": "no active recording"}
        meta = finalize_session(sessions[sid])
        device_active.pop(device, None)
    return {"ok": True, "recording": meta}


@app.get("/api/v1/recordings")
def list_recordings(
    device: str | None = None,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if device:
        require_device_access(user, device)
    with lock:
        items = list(recordings_index)
    items = [
        r
        for r in items
        if tenant_store.can_access_device(user, str(r.get("device") or ""))
    ]
    devices = sorted({str(r.get("device")) for r in items if r.get("device")})
    if device:
        items = [r for r in items if r.get("device") == device]
    for r in items:
        if r.get("mode") == "video":
            attach_existing_thumb(r)
    with lock:
        active = None
        sid = device_active.get(device) if device else None
        if sid and sid in sessions and sessions[sid].ended is None:
            s = sessions[sid]
            active = {
                "session_id": s.session_id,
                "mode": s.mode,
                "elapsed_sec": round(time.time() - s.started, 1),
                "pcm_bytes": len(s.pcm),
                "frames": s.frame_count,
            }
    return {"ok": True, "active": active, "items": items, "devices": devices}


@app.get("/api/v1/recordings/file")
def get_recording_file(
    path: str,
    download: int = 0,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
    access_token: str | None = None,
):
    """Serve a recording file. download=1 forces attachment + filename."""
    user = current_user(authorization, x_tenant_token, access_token, required=True)
    rel = Path(path)
    if rel.is_absolute() or ".." in rel.parts:
        raise HTTPException(400, "invalid path")
    if rel.parts:
        require_device_access(user, rel.parts[0])
    full = (BASE / rel).resolve()
    if not str(full).startswith(str(BASE.resolve())) or not full.exists():
        raise HTTPException(404, "not found")
    suffix = full.suffix.lower()
    media = {
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".mp4": "video/mp4",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }.get(suffix, "application/octet-stream")
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    if download:
        return FileResponse(
            full,
            media_type=media,
            filename=full.name,
            content_disposition_type="attachment",
            headers=headers,
        )
    return FileResponse(full, media_type=media, headers=headers)


@app.get("/api/v1/recordings/thumb")
def get_recording_thumb(
    session_id: str,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
    access_token: str | None = None,
):
    """JPEG still from a video recording (YouTube-style thumbnail)."""
    user = current_user(authorization, x_tenant_token, access_token, required=True)
    with lock:
        item = next((r for r in recordings_index if r.get("session_id") == session_id), None)
    if not item:
        raise HTTPException(404, "not found")
    require_device_access(user, str(item.get("device") or ""))
    rel = extract_thumb_from_mp4(item)
    if not rel:
        raise HTTPException(404, "no thumbnail")
    full = (BASE / rel).resolve()
    if not str(full).startswith(str(BASE.resolve())) or not full.exists():
        raise HTTPException(404, "not found")
    return FileResponse(
        full,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _unlink_rel(rel) -> None:
    if not rel:
        return
    path = (BASE / str(rel)).resolve()
    if not str(path).startswith(str(BASE.resolve())):
        return
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink(missing_ok=True)
    except Exception:
        pass


def delete_recording(session_id: str) -> bool:
    with lock:
        item = next((r for r in recordings_index if r.get("session_id") == session_id), None)
        if not item:
            return False
        recordings_index[:] = [r for r in recordings_index if r.get("session_id") != session_id]
        persist_recordings_index()
    for key in ("wav", "m4a", "mp4", "thumb"):
        _unlink_rel(item.get(key))
    device = item.get("device") or ""
    safe = str(session_id).replace("/", "_")
    if device:
        _unlink_rel(Path(device) / "recordings" / f"{safe}_frames")
        _unlink_rel(Path(device) / "recordings" / f"{safe}.jpg")
    return True


@app.delete("/api/v1/recordings")
def api_delete_recording(
    session_id: str,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    with lock:
        item = next((r for r in recordings_index if r.get("session_id") == session_id), None)
    if not item:
        raise HTTPException(404, "not found")
    require_device_access(user, str(item.get("device") or ""))
    if not delete_recording(session_id):
        raise HTTPException(404, "not found")
    return {"ok": True, "session_id": session_id}


@app.post("/api/v1/recordings/bulk-delete")
async def api_bulk_delete_recordings(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    body = await req.json()
    ids = body.get("session_ids") or []
    device = (body.get("device") or "").strip() or None
    mode = (body.get("mode") or "").strip() or None
    with lock:
        items = list(recordings_index)
    if not ids and device:
        require_device_access(user, device)
        ids = [
            r.get("session_id")
            for r in items
            if r.get("device") == device and (not mode or r.get("mode") == mode)
        ]
    n = 0
    for sid in ids:
        if not sid:
            continue
        item = next((r for r in items if r.get("session_id") == sid), None)
        if not item:
            continue
        try:
            require_device_access(user, str(item.get("device") or ""))
        except HTTPException:
            continue
        if delete_recording(str(sid)):
            n += 1
    return {"ok": True, "deleted": n}


_snap_cache: dict[str, tuple[float, bytes]] = {}


def upright_latest(device: str) -> bytes | None:
    """Rotated snapshot for still images. Cached per frame so it costs nothing
    on the live path, which now ships the raw device JPEG."""
    with lock:
        data = latest.get(device)
        ts = latest_ts.get(device, 0.0)
        nv_on = bool(device_state.get(device, {}).get("nightvision"))
    if not data:
        return None
    key = f"{device}|{1 if nv_on else 0}"
    hit = _snap_cache.get(key)
    if hit and hit[0] == ts:
        return hit[1]
    out = rotate_jpeg(data, CAMERA_ROTATE)
    if nv_on:
        out = nightvision_jpeg(out)
    _snap_cache[key] = (ts, out)
    return out


@app.get("/api/v1/latest.jpg")
def latest_jpg(
    device: str = "bodycam-01",
    annotate: int = 0,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
    access_token: str | None = None,
):
    user = current_user(authorization, x_tenant_token, access_token, required=True)
    require_device_access(user, device)
    data = upright_latest(device)
    if data is None:
        return JSONResponse({"error": "no frame"}, 404)
    if annotate and face_engine:
        data = face_engine.annotate_jpeg(device, data)
    return Response(
        data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/v1/mjpeg")
async def mjpeg(
    request: Request,
    device: str = "bodycam-01",
    annotate: int = 0,
    access_token: str | None = None,
):
    user = current_user(
        request.headers.get("authorization"),
        request.headers.get("x-tenant-token"),
        access_token,
        required=True,
    )
    require_device_access(user, device)
    global _mjpeg_live
    with _mjpeg_gate:
        if _mjpeg_live >= MJPEG_MAX:
            return JSONResponse({"error": "too many viewers"}, status_code=503)
        _mjpeg_live += 1
    period = 1.0 / LIVE_FPS

    async def gen():
        global _mjpeg_live
        last = b""
        last_sent = 0.0
        try:
            while True:
                if await request.is_disconnected():
                    return
                f = upright_latest(device)
                now = time.monotonic()
                if f and f != last and (now - last_sent) >= period:
                    last = f
                    last_sent = now
                    yield (
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(f)).encode()
                        + b"\r\n\r\n"
                        + f
                        + b"\r\n"
                    )
                    # 10-user scene: tight loop instead of 50 ms tick so 30 fps
                    # frames can flush as soon as a new one lands.
                    await asyncio.sleep(0)
                else:
                    # 10-user scene: 50 ms idle tick capped the MJPEG FPS at 20
                    # even when the device was pumping 30. 10 ms keeps the loop
                    # busy without burning CPU when no new frame has arrived.
                    await asyncio.sleep(0.01)
        finally:
            with _mjpeg_gate:
                _mjpeg_live = max(0, _mjpeg_live - 1)

    return StreamingResponse(
        gen(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.websocket("/ws/device")
async def ws_device(websocket: WebSocket):
    """Persistent ESP32 ingest socket. Binary packet: 0x01 JPEG, 0x02 PCM.
    Also used for server→device TEXT frames (currently peer-SOS broadcasts).
    """
    await websocket.accept()
    device = websocket.query_params.get("device") or ""
    token = websocket.query_params.get("token") or ""

    if not device_token_ok(device, token):
        print(f"[ws-device] auth failed device={device or '-'}", flush=True)
        await websocket.close(code=1008)
        return
    if tenant_store is not None:
        tenant_store.ensure_device(device)
    touch_device(device)
    print(f"[ws-device] connected {device}", flush=True)
    with _sockets_lock:
        device_sockets[device] = websocket
    threading.Thread(
        target=lambda d=device: _safe_standby(d),
        name=f"ptt-standby-{device}",
        daemon=True,
    ).start()

    async def ingest():
        while True:
            try:
                msg = await websocket.receive()
            except WebSocketDisconnect:
                return
            except Exception:
                return
            if msg.get("type") == "websocket.disconnect":
                return
            data = msg.get("bytes")
            if not data or len(data) < 2:
                continue
            kind = data[0]
            payload = bytes(data[1:])
            try:
                if kind == 0x02:
                    enqueue_pcm(device, payload, None, None)
                elif kind == 0x01:
                    accept_jpeg(device, payload, None, "video")
                touch_device(device)
            except Exception as e:
                print(f"[ws-device] ingest {device}: {e}", flush=True)

    async def speaker_down():
        # Radio downlink used to share /ws/device with JPEG; the cam rarely
        # processed inbound BIN while TX was busy. Speaker audio is idle here.
        while True:
            await asyncio.sleep(1.0)

    ingest_task = asyncio.create_task(ingest())
    speaker_task = asyncio.create_task(speaker_down())
    try:
        await ingest_task
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[ws-device] {device} error: {e}", flush=True)
    finally:
        speaker_task.cancel()
        try:
            await speaker_task
        except Exception:
            pass
        with _sockets_lock:
            if device_sockets.get(device) is websocket:
                device_sockets.pop(device, None)
        print(f"[ws-device] disconnected {device}", flush=True)


@app.websocket("/ws/audio")
async def ws_audio(websocket: WebSocket):
    """ESP32 mic uplink + HT radio downlink on one socket (no JPEG HOL).

    Uplink: raw s16le PCM (unchanged mic path).
    Downlink: 0x03 + s16le → bodycam speaker.
    """
    await websocket.accept()
    device = websocket.query_params.get("device") or ""
    token = websocket.query_params.get("token") or ""

    if not device_token_ok(device, token):
        print(f"[ws-audio] auth failed device={device or '-'}", flush=True)
        await websocket.close(code=4401)
        return
    print(f"[ws-audio] connected {device}", flush=True)
    sent = 0

    async def recv_mic():
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            data = msg.get("bytes")
            if not data:
                continue
            enqueue_pcm(device, bytes(data), None, None)

    async def speaker_down():
        nonlocal sent
        while True:
            try:
                pcm = pqtalkie.pop_radio_pcm(device)
                if pcm:
                    # Opus chunks can be >>4 KB; send in pieces — never drop the head.
                    off = 0
                    while off < len(pcm):
                        piece = pcm[off : off + 4096]
                        off += len(piece)
                        await websocket.send_bytes(b"\x03" + piece)
                        sent += 1
                        if sent <= 8 or sent % 50 == 0:
                            print(
                                f"[ptt] {device} speaker out #{sent} bytes={len(piece)} "
                                f"qleft={len(pcm) - off}",
                                flush=True,
                            )
                        # Yield so other device sockets can accept/read.
                        await asyncio.sleep(0)
                else:
                    await asyncio.sleep(0.02)
            except WebSocketDisconnect:
                return
            except Exception as e:
                print(f"[ws-audio] speaker {device}: {e}", flush=True)
                await asyncio.sleep(0.25)

    recv_task = asyncio.create_task(recv_mic())
    spk_task = asyncio.create_task(speaker_down())
    try:
        done, pending = await asyncio.wait(
            {recv_task, spk_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception() if not t.cancelled() else None
            if exc:
                raise exc
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[ws-audio] {device} error: {e}", flush=True)
    finally:
        recv_task.cancel()
        spk_task.cancel()
        print(f"[ws-audio] disconnected {device}", flush=True)


@app.websocket("/ws/liveaudio")
async def ws_live_audio(
    websocket: WebSocket,
    device: str = "bodycam-01",
    raw: int = 0,
    access_token: str | None = None,
):
    """Browser voice socket — audio only, on its own TCP connection.

    Voice used to share /ws/live with the JPEGs, so every 20 ms packet queued
    behind a 25 KB frame on the same stream. That head-of-line stall was the
    delay, and the bursty arrival that followed was the crackle. Alone on a
    socket, a packet is on the wire the moment it exists.

    raw=1 taps the mic before the voice chain. Diagnostics use this socket
    rather than /api/v1/pcm because the chunked HTTP stream silently loses
    chunks when the reader falls behind, which corrupts any measurement.
    """
    token = access_token or websocket.query_params.get("access_token")
    try:
        user = current_user(None, None, token, required=True)
        require_device_access(user, device)
    except HTTPException:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    ring = audio_raw if raw else audio_live
    last_seq = 0
    primed = False

    async def sender():
        nonlocal last_seq, primed
        while True:
            with lock:
                buf = list(ring.get(device, ()))
            if buf:
                if not primed:
                    # Join at the live edge. Replaying the backlog would start
                    # the session already a second behind.
                    last_seq = buf[-1][0] - 1
                    primed = True
                elif buf[-1][0] - last_seq > 15:
                    # Packets are 20 ms. Fifteen behind is 300 ms — join the
                    # live edge instead of playing a late backlog.
                    last_seq = buf[-1][0] - 1
                for seq, chunk in buf:
                    if seq > last_seq:
                        await websocket.send_bytes(chunk)
                        last_seq = seq
            await asyncio.sleep(0.012)

    try:
        await _ws_send_until_close(websocket, sender)
    except WebSocketDisconnect:
        return
    except Exception:
        return


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket, device: str = "bodycam-01", access_token: str | None = None):
    """Browser video socket: newest JPEG as sent by the cam, plus face/YOLO overlay.

    Audio deliberately lives on /ws/liveaudio instead of here.
    """
    token = access_token or websocket.query_params.get("access_token")
    try:
        user = current_user(None, None, token, required=True)
        require_device_access(user, device)
    except HTTPException:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    await websocket.send_text(
        json.dumps({"t": "cfg", "rotate": CAMERA_ROTATE}, separators=(",", ":"))
    )
    last_jpeg_ts = -1.0
    last_overlay = ""
    last_objects = ""

    async def sender():
        nonlocal last_jpeg_ts, last_overlay, last_objects
        while True:
            t0 = time.monotonic()
            with lock:
                jpeg = latest.get(device)
                jpeg_ts = latest_ts.get(device, 0.0)

            if jpeg is not None and jpeg_ts > 0 and jpeg_ts != last_jpeg_ts:
                await websocket.send_bytes(b"\x01" + jpeg)
                last_jpeg_ts = jpeg_ts
                if face_engine:
                    ov = face_engine.live_overlay(device)
                    blob = json.dumps({"t": "faces", **ov}, separators=(",", ":"))
                    if blob != last_overlay:
                        last_overlay = blob
                        await websocket.send_text(blob)
                if object_engine:
                    ov = objects_overlay_for(device)
                    blob = json.dumps({"t": "objects", **ov}, separators=(",", ":"))
                    if blob != last_objects:
                        last_objects = blob
                        await websocket.send_text(blob)

            # 10-user scene: 0.015 = 67 fps poll, fine for 30 fps. Lower to
            # 0.005 only if the device streams >60 fps later.
            await asyncio.sleep(0.005)

    try:
        await _ws_send_until_close(websocket, sender)
    except WebSocketDisconnect:
        return
    except Exception:
        return


@app.get("/api/v1/faces")
def list_faces(
    device: str | None = None,
    limit: int = 40,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if not face_engine:
        return {"ok": False, "items": [], "status": {}, "devices": []}
    if device:
        require_device_access(user, device)
    status = face_engine.status(device) if device else {}
    items = face_engine.list_captures(device, limit=limit) if limit else []
    items = [c for c in items if tenant_store.can_access_device(user, str(c.get("device") or ""))]
    devices = [
        d for d in face_engine.capture_devices() if tenant_store.can_access_device(user, d)
    ]
    return {
        "ok": True,
        "status": status,
        "items": items,
        "devices": devices,
    }


@app.get("/api/v1/faces/registered")
def list_registered_faces(
    device: str | None = None,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    assert user is not None and tenant_store is not None
    if not face_engine:
        return {"ok": False, "items": []}
    items = face_engine.list_registered(None)
    # Keep identities whose sample devices are visible to this tenant.
    filtered = []
    for item in items:
        devs = item.get("devices") or ([item.get("device")] if item.get("device") else [])
        if any(tenant_store.can_access_device(user, str(d)) for d in devs if d):
            filtered.append(item)
        elif user.role == "superadmin":
            filtered.append(item)
    return {"ok": True, "items": filtered}


@app.post("/api/v1/faces/enroll")
async def enroll_face_upload(
    file: UploadFile = File(...),
    label: str = Form(...),
    device: str = Form("bodycam-01"),
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Register a name + photo so live recognition can match this person."""
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    label = (label or "").strip()
    if not label:
        raise HTTPException(400, "nama wajib diisi")
    raw = await file.read()
    if not raw or len(raw) < 32:
        raise HTTPException(400, "file kosong")
    if len(raw) > 12 * 1024 * 1024:
        raise HTTPException(400, "file terlalu besar")
    try:
        item = face_engine.enroll_from_image(device, raw, label)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "item": item}


@app.post("/api/v1/faces/bulk-delete")
async def bulk_delete_faces(
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    body = await req.json()
    ids = body.get("ids") or []
    device = (body.get("device") or "").strip() or None
    if ids:
        allowed = []
        for fid in ids:
            item = next((c for c in face_engine.list_captures(None, limit=5000) if c.get("id") == str(fid)), None)
            if not item:
                continue
            try:
                require_device_access(user, str(item.get("device") or ""))
            except HTTPException:
                continue
            allowed.append(str(fid))
        n = face_engine.delete_captures(allowed) if allowed else 0
    elif device:
        require_device_access(user, device)
        n = face_engine.delete_unlabeled_for_device(device)
    else:
        raise HTTPException(400, "ids or device required")
    return {"ok": True, "deleted": n}


@app.delete("/api/v1/faces/{face_id}")
def delete_face(
    face_id: str,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    item = next((c for c in face_engine.list_captures(None, limit=5000) if c.get("id") == face_id), None)
    if not item:
        raise HTTPException(404, "face not found")
    require_device_access(user, str(item.get("device") or ""))
    if not face_engine.delete_capture(face_id):
        raise HTTPException(404, "face not found")
    return {"ok": True, "id": face_id}


@app.post("/api/v1/faces/{face_id}/register")
async def register_face(
    face_id: str,
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    body = await req.json()
    label = (body.get("label") or "").strip()
    if not label:
        raise HTTPException(400, "label required")
    existing = next((c for c in face_engine.list_captures(None, limit=5000) if c.get("id") == face_id), None)
    if not existing:
        raise HTTPException(404, "face not found")
    require_device_access(user, str(existing.get("device") or ""))
    item = face_engine.set_label(face_id, label)
    if not item:
        raise HTTPException(404, "face not found")
    return {"ok": True, "item": item}


@app.delete("/api/v1/faces/registered/{label}")
def unregister_face(
    label: str,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    assert tenant_store is not None and user is not None
    items = face_engine.list_registered(None)
    for item in items:
        if item.get("label") != label:
            continue
        devs = item.get("devices") or ([item.get("device")] if item.get("device") else [])
        for d in devs:
            if d:
                require_device_access(user, str(d))
    n = face_engine.unregister_label(label)
    return {"ok": True, "cleared": n}


@app.post("/api/v1/faces/enable")
def faces_enable(
    device: str = "bodycam-01",
    enabled: int = 1,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    face_engine.set_enabled(device, bool(enabled))
    return {"ok": True, "device": device, "enabled": bool(enabled)}


@app.post("/api/v1/faces/watch")
def faces_watch(
    device: str = "",
    on: int = 1,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Heartbeat from the dashboard that has this camera fullscreen."""
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    device = (device or "").strip()
    if not device:
        raise HTTPException(400, "device required")
    require_device_access(user, device)
    face_engine.note_watch(device, bool(on))
    return {"ok": True, "device": device, "watching": face_engine.watching(device)}


@app.get("/api/v1/objects")
def list_objects(
    device: str | None = None,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not object_engine:
        return {"ok": False, "items": [], "status": {}}
    if device:
        require_device_access(user, device)
    if device:
        status = objects_overlay_for(device)
        items = []
        boxes = status.get("bboxes") or []
        scores = status.get("scores") or []
        labels = status.get("labels") or []
        pri = status.get("priority") or []
        for i, bbox in enumerate(boxes):
            items.append(
                {
                    "device": device,
                    "label": labels[i] if i < len(labels) else "object",
                    "score": scores[i] if i < len(scores) else 0.0,
                    "bbox": bbox,
                    "priority": bool(pri[i]) if i < len(pri) else False,
                }
            )
    else:
        status = object_engine.status(None)
        items = object_engine.list_detections(None)
        if face_engine:
            fused = []
            by_dev: dict[str, list] = {}
            for it in items:
                by_dev.setdefault(str(it.get("device") or ""), []).append(it)
            for did, group in by_dev.items():
                ov = {
                    "bboxes": [g["bbox"] for g in group],
                    "scores": [g["score"] for g in group],
                    "labels": [g["label"] for g in group],
                    "priority": [g["priority"] for g in group],
                }
                ov = relabel_persons_with_faces(ov, face_engine.live_overlay(did))
                for i, g in enumerate(group):
                    g = dict(g)
                    if i < len(ov.get("labels") or []):
                        g["label"] = ov["labels"][i]
                    fused.append(g)
            items = fused
    assert tenant_store is not None and user is not None
    items = [i for i in items if tenant_store.can_access_device(user, str(i.get("device") or ""))]
    return {"ok": True, "status": status, "items": items}


@app.post("/api/v1/objects/enable")
def objects_enable(
    device: str = "bodycam-01",
    enabled: int = 1,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    require_device_access(user, device)
    if not object_engine:
        raise HTTPException(503, "object engine not ready")
    object_engine.set_enabled(device, bool(enabled))
    return {"ok": True, "device": device, "enabled": bool(enabled)}


@app.post("/api/v1/objects/watch")
def objects_watch(
    device: str = "",
    on: int = 1,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    user = current_user(authorization, x_tenant_token, required=True)
    if not object_engine:
        raise HTTPException(503, "object engine not ready")
    device = (device or "").strip()
    if not device:
        raise HTTPException(400, "device required")
    require_device_access(user, device)
    object_engine.note_watch(device, bool(on))
    return {"ok": True, "device": device, "watching": object_engine.watching(device)}


@app.patch("/api/v1/faces/{face_id}")
async def label_face(
    face_id: str,
    req: Request,
    authorization: str | None = Header(None),
    x_tenant_token: str | None = Header(None),
):
    """Set label for recognition (registers the face under that name)."""
    user = current_user(authorization, x_tenant_token, required=True)
    if not face_engine:
        raise HTTPException(503, "face engine not ready")
    existing = next((c for c in face_engine.list_captures(None, limit=5000) if c.get("id") == face_id), None)
    if not existing:
        raise HTTPException(404, "face not found")
    require_device_access(user, str(existing.get("device") or ""))
    body = await req.json()
    label = body.get("label")
    item = face_engine.set_label(face_id, label)
    if not item:
        raise HTTPException(404, "face not found")
    return {"ok": True, "item": item}


@app.get("/api/v1/pcm")
async def pcm_stream(device: str = "bodycam-01", raw: int = 0):
    """Live s16le mono PCM — only real samples, no fake silence (avoids stutter).

    raw=1 taps the mic before the voice chain, for diagnosing noise.
    """
    ring = audio_raw if raw else audio_live

    async def gen():
        last_seq = 0
        buf = ring.get(device)
        if buf:
            last_seq = buf[-1][0]
        while True:
            sent = False
            buf = ring.get(device)
            if buf:
                for seq, chunk in list(buf):
                    if seq > last_seq:
                        last_seq = seq
                        sent = True
                        yield chunk
            if not sent:
                await asyncio.sleep(0.015)
            else:
                await asyncio.sleep(0.001)

    return StreamingResponse(
        gen(),
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Audio-Format": "s16le",
            "X-Audio-Rate": str(SAMPLE_RATE),
            "X-Audio-Channels": "1",
        },
    )


@app.get("/api/v1/ext")
def ext_catalog():
    """How other apps pull live bodycam data. Does not reveal tokens."""
    host = "http://45.250.101.17:7890"
    return {
        "ok": True,
        "auth": {
            "header": "X-Api-Token: <token>",
            "bearer": "Authorization: Bearer <token>",
            "query": "?token=<token>  (required for <img>, MJPEG, WebSocket)",
        },
        "tokens": {
            "master": "BODYCAM_API_TOKEN — all bodycams",
            "per_device": "BODYCAM_API_TOKENS — one token per bodycam-01/02/03",
        },
        "endpoints": {
            "devices": "GET /api/v1/ext/devices",
            "state": "GET /api/v1/ext/state?device=bodycam-01",
            "snapshot": "GET /api/v1/ext/latest.jpg?device=bodycam-01",
            "mjpeg": "GET /api/v1/ext/mjpeg?device=bodycam-01",
            "pcm": "GET /api/v1/ext/pcm?device=bodycam-01",
            "video_ws": "WS /ws/ext/live?device=bodycam-01&token=<token>",
            "audio_ws": "WS /ws/ext/audio?device=bodycam-01&token=<token>",
        },
        "gps": {
            "modules": "NEO-6M / NEO-7M / NEO-M8N NMEA 9600 on ESP UART1 (GPIO 38 RX, GPIO 39 TX)",
            "fields": "lat, lon, alt, spd (km/h), crs, sats, gps (fix), gps_age_ms",
            "where": "GET /api/v1/ext/devices  and  GET /api/v1/ext/state?device=bodycam-01",
        },
        "examples": {
            "list": f"curl -H 'X-Api-Token: TOKEN' {host}/api/v1/ext/devices",
            "snapshot": f"curl -H 'X-Api-Token: TOKEN' -o live.jpg '{host}/api/v1/ext/latest.jpg?device=bodycam-01'",
            "mjpeg": f"{host}/api/v1/ext/mjpeg?device=bodycam-01&token=TOKEN",
            "video_ws": f"ws://45.250.101.17:7890/ws/ext/live?device=bodycam-01&token=TOKEN",
            "audio_ws": f"ws://45.250.101.17:7890/ws/ext/audio?device=bodycam-01&token=TOKEN",
        },
        "video_ws_format": "binary 0x01 + JPEG bytes; text JSON {t:cfg|faces,...}",
        "audio_format": "raw PCM s16le mono 16000 Hz",
    }


@app.get("/api/v1/ext/devices")
def ext_devices(
    token: str | None = None,
    x_api_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    scope = resolve_api_scope(_incoming_api_token(token, x_api_token, authorization))
    with lock:
        known = set(online_ids()) | set(latest.keys()) | set(device_state.keys())
        if scope != "all":
            known = {scope} if scope in known else {scope}
        now = time.time()
        items = []
        for device in sorted(known):
            ts = latest_ts.get(device, 0.0)
            st = device_state.get(device) or {}
            age = round(now - ts, 2) if ts else None
            online = bool(ts and (now - ts) <= ONLINE_TTL)
            if not online and st.get("ts"):
                online = (now - float(st["ts"])) <= ONLINE_TTL
            items.append({
                "id": device,
                "online": online,
                "has_video": bool(latest.get(device) and ts and (now - ts) <= ONLINE_TTL),
                "age_s": age,
                "state": {
                    "stream": bool(st.get("stream")),
                    "audio": bool(st.get("audio")),
                    "video": bool(st.get("video")),
                    "nightvision": bool(st.get("nightvision")),
                    "ptt": bool(st.get("ptt")),
                    "sos": bool(st.get("sos")),
                    "rssi": st.get("rssi"),
                    "gps": bool(st.get("gps")),
                    "lat": st.get("lat"),
                    "lon": st.get("lon"),
                    "alt": st.get("alt"),
                    "spd": st.get("spd"),
                    "crs": st.get("crs"),
                    "sats": st.get("sats"),
                    "gps_age_ms": st.get("gps_age_ms"),
                },
            })
    return {"ok": True, "devices": items}


@app.get("/api/v1/ext/state")
def ext_state(
    device: str | None = None,
    token: str | None = None,
    x_api_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    scope = resolve_api_scope(_incoming_api_token(token, x_api_token, authorization), device)
    unit = ext_unit(scope, device)
    return get_device_state(unit)


@app.get("/api/v1/ext/latest.jpg")
def ext_latest_jpg(
    device: str | None = None,
    annotate: int = 0,
    token: str | None = None,
    x_api_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    scope = resolve_api_scope(_incoming_api_token(token, x_api_token, authorization), device)
    unit = ext_unit(scope, device)
    return latest_jpg(unit, annotate)


@app.get("/api/v1/ext/mjpeg")
async def ext_mjpeg(
    device: str | None = None,
    annotate: int = 0,
    token: str | None = None,
    x_api_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    scope = resolve_api_scope(_incoming_api_token(token, x_api_token, authorization), device)
    unit = ext_unit(scope, device)
    return await mjpeg(unit, annotate)


@app.get("/api/v1/ext/pcm")
async def ext_pcm(
    device: str | None = None,
    raw: int = 0,
    token: str | None = None,
    x_api_token: str | None = Header(None),
    authorization: str | None = Header(None),
):
    scope = resolve_api_scope(_incoming_api_token(token, x_api_token, authorization), device)
    unit = ext_unit(scope, device)
    return await pcm_stream(unit, raw)


@app.websocket("/ws/ext/live")
async def ws_ext_live(websocket: WebSocket, device: str = "bodycam-01"):
    await websocket.accept()
    token = websocket.query_params.get("token") or websocket.headers.get("x-api-token") or _bearer(
        websocket.headers.get("authorization")
    )
    try:
        scope = resolve_api_scope(token, device)
        unit = ext_unit(scope, device)
    except HTTPException:
        await websocket.close(code=4401)
        return
    await websocket.send_text(
        json.dumps({"t": "cfg", "rotate": CAMERA_ROTATE, "device": unit}, separators=(",", ":"))
    )
    last_jpeg_ts = -1.0
    last_overlay = ""
    last_objects = ""

    async def sender():
        nonlocal last_jpeg_ts, last_overlay, last_objects
        while True:
            t0 = time.monotonic()
            with lock:
                jpeg = latest.get(unit)
                jpeg_ts = latest_ts.get(unit, 0.0)
            if jpeg is not None and jpeg_ts > 0 and jpeg_ts != last_jpeg_ts:
                await websocket.send_bytes(b"\x01" + jpeg)
                last_jpeg_ts = jpeg_ts
                if face_engine:
                    ov = face_engine.live_overlay(unit)
                    blob = json.dumps({"t": "faces", **ov}, separators=(",", ":"))
                    if blob != last_overlay:
                        last_overlay = blob
                        await websocket.send_text(blob)
                if object_engine:
                    ov = objects_overlay_for(unit)
                    blob = json.dumps({"t": "objects", **ov}, separators=(",", ":"))
                    if blob != last_objects:
                        last_objects = blob
                        await websocket.send_text(blob)
            await asyncio.sleep(0.015)

    try:
        await _ws_send_until_close(websocket, sender)
    except WebSocketDisconnect:
        return
    except Exception:
        return


@app.websocket("/ws/ext/audio")
async def ws_ext_audio(websocket: WebSocket, device: str = "bodycam-01", raw: int = 0):
    await websocket.accept()
    token = websocket.query_params.get("token") or websocket.headers.get("x-api-token") or _bearer(
        websocket.headers.get("authorization")
    )
    try:
        scope = resolve_api_scope(token, device)
        unit = ext_unit(scope, device)
    except HTTPException:
        await websocket.close(code=4401)
        return
    ring = audio_raw if raw else audio_live
    last_seq = 0
    primed = False

    async def sender():
        nonlocal last_seq, primed
        while True:
            with lock:
                buf = list(ring.get(unit, ()))
            if buf:
                if not primed:
                    last_seq = buf[-1][0] - 1
                    primed = True
                elif buf[-1][0] - last_seq > 5:
                    last_seq = buf[-1][0] - 1
                for seq, chunk in buf:
                    if seq > last_seq:
                        await websocket.send_bytes(chunk)
                        last_seq = seq
            await asyncio.sleep(0.012)

    try:
        await _ws_send_until_close(websocket, sender)
    except WebSocketDisconnect:
        return
    except Exception:
        return


@app.get("/api/v1/livekit-token")
def api_livekit_token(device: str = "bodycam-02"):
    room = "".join(ch for ch in device if ch.isalnum() or ch in "-_")[:32] or "bodycam"
    if not LIVEKIT_API_SECRET:
        raise HTTPException(503, "livekit is not configured")
    return {
        "ok": True,
        "url": LIVEKIT_PUBLIC_URL,
        "room": room,
        "token": livekit_viewer_token("dashboard", room),
    }


@app.get("/webrtc")
def webrtc_page():
    page = STATIC / "webrtc.html"
    if not page.exists():
        raise HTTPException(404, "webrtc page missing")
    return FileResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/admin")
def admin_page():
    """Standalone superadmin page: create groups/users only (not live)."""
    page = STATIC / "admin.html"
    if not page.exists():
        raise HTTPException(404, "admin page missing")
    return FileResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/")
def ui():
    # The audio worklet is inlined in this page, so a cached copy would keep
    # playing the old jitter buffer after a server update.
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
