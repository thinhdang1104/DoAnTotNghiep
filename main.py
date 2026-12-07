import base64
from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
import sys
import threading
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from ultralytics import YOLO

from database import (
    PARKING_FEE_VND,
    DatabaseConfigurationError,
    DatabaseOperationError,
    WarmDatabaseMirror,
    fetch_overview,
    fetch_parking_session_case,
    fetch_record_images,
    find_active_parking_session,
    initialize_database,
    insert_plate_record,
    now_vn,
)
from face_service import (
    FACE_MATCH_THRESHOLD,
    FaceData,
    FaceService,
    cosine_similarity,
)


BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"
PLATE_MODEL_PATH = BASE_DIR / "weights" / "plate_best.pt"
CHAR_MODEL_PATH = BASE_DIR / "weights" / "chars_best.pt"

CONF_PLATE = 0.40
CONF_CHAR = 0.35
PLATE_IMGSZ = 512
CHAR_IMGSZ = 320

# Bỏ phiếu đồng thuận biển số độc lập trên từng Camera
VOTE_WINDOW_SECONDS = 3.0
VOTE_SAMPLE_INTERVAL_SECONDS = 0.08
VOTE_MIN_SAMPLES = 3
VOTE_MIN_SHARE = 0.70
FAST_VOTE_MIN_SAMPLES = 2
FAST_VOTE_MIN_CHAR_CONF = 0.75

# Cơ chế "Lưu hờ" (Two-Phase Latch): đợi khuôn mặt chuẩn nhất ở Camera đối diện (tối đa 4 giây)
# Ngưỡng độ nét (Laplacian Variance 128x128 trên vùng lõi 70% mặt):
# - Ảnh mặt mờ thực tế (media_1794468081037_1e129541.png) đo được = 13.95
# - Ngưỡng sàn thử nghiệm: FACE_FLOOR_SHARPNESS = 15.0 (chấp nhận sau 0.40s chờ)
# - Ngưỡng chuẩn / chốt tức thì: FACE_MIN_SHARPNESS = FACE_INSTANT_SHARPNESS = 22.0 kèm confidence >= 0.88
FACE_MIN_CONFIDENCE = 0.85
FACE_INSTANT_CONFIDENCE = 0.88
FACE_FLOOR_SHARPNESS = 15.0
FACE_MIN_SHARPNESS = 22.0
FACE_INSTANT_SHARPNESS = 22.0
FACE_SAMPLE_WINDOW_SECONDS = 0.15
FACE_MAX_SHARPNESS_WAIT_SECONDS = 0.40
FACE_PRE_LATCH_LOOKBACK_SECONDS = 1.80
FACE_RECENT_BUFFER_SECONDS = 2.00
LATCH_TIMEOUT_SECONDS = 4.0
MAX_BROWSER_FRAME_B64_CHARS = 2_500_000

# Không còn thấy khung biển số nào trong khoảng này => reset bộ đếm phiếu của cam đó
PLATE_LOST_RESET_SECONDS = 1.5
# Cùng một biển số + cùng một luồng (IN/OUT) không ghi trùng trong khoảng này
PLATE_COOLDOWN_SECONDS = 20.0
# Khóa ngắn hạn chiều ngược lại ngay sau khi xe vừa hoàn tất VÀO hoặc RA
# (tránh việc xe chạy qua mặt camera kia khi di chuyển qua cổng bị bắt nhầm chiều ngược lại)
CROSS_DIRECTION_COOLDOWN_SECONDS = 6.0
FACE_IDLE_EVERY_N_FRAMES = 2

DB_RETRY_SECONDS = 15.0
OVERVIEW_CACHE_MAX_SIZE = 20
SESSION_CASE_CACHE_MAX_SIZE = 64
MAX_PLATE_CROPS_PER_CAM = 8


# ============================================================================
# Chuẩn hóa biển số Việt Nam
# ============================================================================
PLATE_SERIES_RE = re.compile(r"^\d{2}[A-Z]{1,2}\d?$")
PLATE_NUMBER_RE = re.compile(r"^\d{4,5}$")
TO_DIGIT = {"D": "0", "B": "8", "S": "5", "Z": "2", "G": "6"}
TO_LETTER = {"0": "D", "8": "B", "5": "S", "2": "Z", "6": "G", "4": "A"}


def _clean_plate_key(text: str | None) -> str:
    return "".join(ch for ch in str(text or "").upper() if ch.isalnum())


def _try_parse_series_number(raw_chars: list[str], split_at: int) -> tuple[str, str] | None:
    if split_at < 3 or len(raw_chars) - split_at not in (4, 5):
        return None
    chars = list(raw_chars)
    for i in (0, 1):
        chars[i] = TO_DIGIT.get(chars[i], chars[i])
    chars[2] = TO_LETTER.get(chars[2], chars[2])
    # Toàn bộ 4 hoặc 5 ký tự của phần số phía sau đều ép về chữ số
    for i in range(split_at, len(chars)):
        chars[i] = TO_DIGIT.get(chars[i], chars[i])
    series = "".join(chars[:split_at])
    number = "".join(chars[split_at:])
    if PLATE_SERIES_RE.match(series) and PLATE_NUMBER_RE.match(number):
        return f"{series}{number}", f"{series}-{number}"
    return None


def normalize_plate(raw_text: str) -> tuple[str, str] | None:
    """Trả về (khóa bỏ phiếu, chuỗi hiển thị) hoặc None nếu không giống biển số VN."""
    if not raw_text:
        return None
    upper = raw_text.upper()
    chars = [ch for ch in upper if ch.isalnum()]
    if not 7 <= len(chars) <= 10:
        return None

    if upper.count("-") == 1:
        split_at = sum(ch.isalnum() for ch in upper.split("-")[0])
        parsed = _try_parse_series_number(chars, split_at)
        if parsed:
            return parsed

    for num_len in (5, 4):
        parsed = _try_parse_series_number(chars, len(chars) - num_len)
        if parsed:
            return parsed
    return None


# ============================================================================
# Nhận diện trên một khung hình
# ============================================================================
def _box_iou(box_a, box_b) -> float:
    ax1, ay1, ax2, ay2 = box_a
    bx1, by1, bx2, by2 = box_b
    inter_w = max(0, min(ax2, bx2) - max(ax1, bx1))
    inter_h = max(0, min(ay2, by2) - max(ay1, by1))
    inter_area = inter_w * inter_h
    if inter_area == 0:
        return 0.0
    area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
    area_b = max(0, bx2 - bx1) * max(0, by2 - by1)
    union_area = area_a + area_b - inter_area
    return inter_area / union_area if union_area > 0 else 0.0


def _deduplicate_chars(raw_chars, iou_threshold: float = 0.55):
    kept = []
    for candidate in sorted(raw_chars, key=lambda item: item[3], reverse=True):
        if any(_box_iou(candidate[4], existing[4]) > iou_threshold for existing in kept):
            continue
        kept.append(candidate)
    return kept


def _assemble_plate_text(chars) -> str:
    if len(chars) == 1:
        return chars[0][2]

    y_values = [char[1] for char in chars]
    char_heights = [max(1, char[4][3] - char[4][1]) for char in chars]
    avg_char_height = sum(char_heights) / len(char_heights)

    if max(y_values) - min(y_values) < avg_char_height * 0.6:
        return "".join(char[2] for char in sorted(chars, key=lambda char: char[0]))

    threshold = (min(y_values) + max(y_values)) / 2.0
    line_top = sorted((c for c in chars if c[1] < threshold), key=lambda c: c[0])
    line_bottom = sorted((c for c in chars if c[1] >= threshold), key=lambda c: c[0])
    text_top = "".join(char[2] for char in line_top)
    text_bottom = "".join(char[2] for char in line_bottom)
    if text_top and text_bottom:
        return f"{text_top}-{text_bottom}"
    return text_top + text_bottom


# Trên Hugging Face Spaces (ZeroGPU) không được chạm vào CUDA ở tiến trình chính -> ép YOLO chạy CPU
YOLO_DEVICE = "cpu" if (os.getenv("SPACE_ID") or os.getenv("FORCE_CPU") == "1") else None


def _yolo_kwargs() -> dict:
    return {"device": YOLO_DEVICE} if YOLO_DEVICE else {}


def _region_sharpness(
    frame, box: tuple[int, int, int, int], inner_ratio: float = 1.0
) -> float:
    """Đo độ sắc nét quang học (Laplacian Variance chuẩn hóa 128x128) để lọc bỏ ảnh bị rung/nhòe.
    Với khuôn mặt, dùng inner_ratio=0.70 để chỉ đo vùng lõi mặt, tránh nhiễu bởi rèm cửa/nền phía sau.
    """
    if frame is None:
        return 0.0
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = map(int, box)
    if 0.2 <= inner_ratio < 1.0:
        bw, bh = x2 - x1, y2 - y1
        mx = int(round(bw * (1.0 - inner_ratio) * 0.5))
        my = int(round(bh * (1.0 - inner_ratio) * 0.5))
        x1, x2 = x1 + mx, x2 - mx
        y1, y2 = y1 + my, y2 - my
    x1, x2 = max(0, x1), min(w, x2)
    y1, y2 = max(0, y1), min(h, y2)
    if x2 - x1 < 8 or y2 - y1 < 8:
        return 0.0
    roi = frame[y1:y2, x1:x2]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) if roi.ndim == 3 else roi
    gray = cv2.resize(gray, (128, 128), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _crop_to_data_url(
    frame,
    box: tuple[int, int, int, int],
    max_w: int = 360,
    max_h: int = 180,
    pad_ratio: float = 0.06,
) -> str | None:
    """Cắt vùng ảnh (biển số hoặc khuôn mặt), giữ độ nét cao và mã hóa JPEG Data URL."""
    if frame is None:
        return None
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = map(int, box)
    bw, bh = max(1, x2 - x1), max(1, y2 - y1)
    px, py = int(round(bw * pad_ratio)), int(round(bh * pad_ratio))
    cx1, cy1 = max(0, x1 - px), max(0, y1 - py)
    cx2, cy2 = min(w, x2 + px), min(h, y2 + py)
    if cx1 >= cx2 or cy1 >= cy2:
        return None
    crop = frame[cy1:cy2, cx1:cx2]
    ch, cw = crop.shape[:2]
    scale = min(max_w / cw, max_h / ch, 1.0)
    if scale < 1.0:
        crop = cv2.resize(
            crop,
            (max(1, round(cw * scale)), max(1, round(ch * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        return None
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _save_snapshot_to_disk(kind: str, plate_number: str, data_url: str | None) -> None:
    """Lưu thêm bản sao file ảnh (.jpg) vào data/snapshots/ khi bật cờ SAVE_DISK_SNAPSHOTS=1."""
    if os.getenv("SAVE_DISK_SNAPSHOTS", "0").strip().lower() not in ("1", "true", "yes"):
        return
    if not data_url or "," not in data_url:
        return
    try:
        snap_dir = BASE_DIR / "data" / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        safe_plate = "".join(ch for ch in str(plate_number) if ch.isalnum() or ch in "-_")
        ts = now_vn().strftime("%Y%m%d_%H%M%S")
        raw_bytes = base64.b64decode(data_url.split(",", 1)[1])
        (snap_dir / f"{ts}_{safe_plate}_{kind}.jpg").write_bytes(raw_bytes)
    except Exception:
        pass


def _extract_plates_from_result(frame, result, char_model: YOLO):
    names = char_model.names
    height, width = frame.shape[:2]
    plate_present = False
    readings: dict[str, str] = {}
    reading_confs: dict[str, float] = {}
    plate_boxes: list[dict] = []
    plate_crops: dict[str, tuple[float, str]] = {}

    for box in result.boxes:
        x1, y1, x2, y2 = map(int, box.xyxy[0])
        x1, x2 = max(0, x1), min(width, x2)
        y1, y2 = max(0, y1), min(height, y2)
        if x1 >= x2 or y1 >= y2:
            continue

        plate_present = True
        crop = frame[y1:y2, x1:x2]
        char_res = char_model.predict(
            crop, conf=CONF_CHAR, iou=0.5, imgsz=CHAR_IMGSZ, verbose=False, **_yolo_kwargs()
        )[0]

        raw_chars = []
        for char_box in char_res.boxes:
            cx1, cy1, cx2, cy2 = map(int, char_box.xyxy[0])
            raw_chars.append(
                (
                    (cx1 + cx2) / 2.0,
                    (cy1 + cy2) / 2.0,
                    names[int(char_box.cls[0])],
                    float(char_box.conf[0]),
                    (cx1, cy1, cx2, cy2),
                )
            )

        chars = _deduplicate_chars(raw_chars)
        raw_text = _assemble_plate_text(chars) if chars else ""
        avg_char_conf = (
            round(sum(c[3] for c in chars) / len(chars), 4) if chars else 0.0
        )

        normalized = normalize_plate(raw_text)
        label = normalized[1] if normalized else (raw_text or "?")
        if normalized:
            p_key, p_disp = normalized
            readings[p_key] = p_disp
            if avg_char_conf > reading_confs.get(p_key, 0.0):
                reading_confs[p_key] = avg_char_conf
            plate_sharpness = _region_sharpness(frame, (x1, y1, x2, y2))
            crop_url = _crop_to_data_url(
                frame, (x1, y1, x2, y2), max_w=360, max_h=180, pad_ratio=0.06
            )
            if crop_url:
                prev = plate_crops.get(p_key)
                if prev is None or plate_sharpness >= prev[0]:
                    plate_crops[p_key] = (plate_sharpness, crop_url)

        plate_boxes.append(
            {
                "x1": round(x1 / width, 4),
                "y1": round(y1 / height, 4),
                "x2": round(x2 / width, 4),
                "y2": round(y2 / height, 4),
                "label": label,
                "valid": bool(normalized),
            }
        )

    return plate_present, readings, plate_boxes, plate_crops, reading_confs


def detect_plates(frame, plate_model: YOLO, char_model: YOLO):
    result = plate_model.predict(
        frame, conf=CONF_PLATE, iou=0.5, imgsz=PLATE_IMGSZ, verbose=False, **_yolo_kwargs()
    )[0]
    plate_present, readings, plate_boxes, plate_crops, _ = _extract_plates_from_result(
        frame, result, char_model
    )
    return plate_present, readings, plate_boxes, plate_crops


def get_vote_result(observations):
    if not observations:
        return None
    votes = Counter(item[1] for item in observations)
    key, vote_count = votes.most_common(1)[0]
    display = Counter(item[2] for item in observations if item[1] == key).most_common(1)[0][0]
    return key, display, vote_count, vote_count / len(observations), len(observations)


def is_vote_confirmed(vote_result, observations=None) -> bool:
    if vote_result is None:
        return False
    key, _, _, vote_share, sample_count = vote_result
    if sample_count >= VOTE_MIN_SAMPLES and vote_share >= VOTE_MIN_SHARE:
        return True
    if (
        observations is not None
        and len(observations) >= FAST_VOTE_MIN_SAMPLES
        and vote_share >= VOTE_MIN_SHARE
    ):
        tail = list(observations)[-FAST_VOTE_MIN_SAMPLES:]
        if all(
            len(item) >= 4
            and item[1] == key
            and float(item[3]) >= FAST_VOTE_MIN_CHAR_CONF
            for item in tail
        ):
            return True
    return False


def _face_score(face: FaceData, frame) -> tuple[float, float]:
    """Trả về (tổng điểm chất lượng, độ sắc nét Laplacian vùng lõi 70%) của khuôn mặt."""
    sharpness = _region_sharpness(frame, face.box, inner_ratio=0.70)
    score = (face.confidence ** 2) * math.pow(max(1.0, face.area), 0.25) * max(1.0, sharpness)
    return score, sharpness


def _face_candidate_rank(score: float, sharpness: float) -> tuple[int, float]:
    """Xếp hạng ứng viên khuôn mặt theo bậc độ nét (Chuẩn >= 22.0 > Sàn >= 15.0 > Mờ < 15.0)
    để mặt lớn nhưng mờ (< 15.0) không bao giờ chiếm vị trí của mặt nhỏ nhưng đủ nét."""
    if sharpness >= FACE_MIN_SHARPNESS:
        tier = 2
    elif sharpness >= FACE_FLOOR_SHARPNESS:
        tier = 1
    else:
        tier = 0
    return (tier, score)


# ============================================================================
# Trạng thái riêng của từng Camera (Cam 1 & Cam 2)
# ============================================================================
class CameraUnitState:
    """Lưu trạng thái hình ảnh, bỏ phiếu biển số và bộ đệm khuôn mặt của 1 Camera."""

    def __init__(self, cam_id: int, default_port: int) -> None:
        self.cam_id = cam_id
        self.device_index = default_port
        self.active = False
        self.mode: str | None = None
        self.latest_boxes: dict = {"plates": [], "faces": []}
        self.current_plates: list[str] = []
        self.plate_in_view = False
        self.current_faces: list[float] = []
        self.ambiguous_frame = False
        self.reset_tracking()

    def clear_display(self) -> None:
        self.latest_boxes = {"plates": [], "faces": []}
        self.current_plates = []
        self.plate_in_view = False
        self.current_faces = []
        self.ambiguous_frame = False

    def reset_tracking(self) -> None:
        self.observations: deque = deque()
        self.plate_crops: dict[str, tuple[float, str]] = {}
        self.last_sample_time = 0.0
        self.last_plate_seen: float | None = None
        # Lưu các khuôn mặt chuẩn gần nhất (now, score, confidence, frame, box, sharpness)
        self.recent_faces: deque = deque()


# ============================================================================
# Trạng thái hệ thống 2 Camera đối xứng (Cam 1 ↔ Cam 2 chéo luồng)
# ============================================================================
class SystemState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.control_lock = threading.Lock()
        self.db_write_lock = threading.Lock()

        self.plate_model: YOLO | None = None
        self.char_model: YOLO | None = None
        self.face_service: FaceService | None = None
        self.models_ready = False

        self.database_ready = False
        self.database_error: str | None = None
        self.records_version = 0
        self.last_committed_event: dict | None = None
        self.warm_mirror = WarmDatabaseMirror()
        self.overview_cache: dict[tuple, dict] = {}
        self.overview_summary_cache: dict[tuple, dict] = {}
        self.session_case_cache: dict[tuple[int, int], dict] = {}
        self.overview_cache_date: str = ""
        self.writer_stop = threading.Event()
        self.writer_thread: threading.Thread | None = None
        self.commit_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="datn_db_commit"
        )
        self.committing_plates: set[str] = set()

        # Hai camera đối xứng (bật/tắt riêng từng camera, tách biệt thiết bị khi bật cả 2):
        # - Cam nào chốt Biển số trước thì Cam đối diện (3 - plate_cam) bắt buộc xác thực Khuôn mặt
        # - Chiều VÀO (IN) / RA (OUT) tự động xác định theo trạng thái xe đang trong bãi (IN_PARKING)
        self.running = False
        self.infer_lock = threading.Lock()
        self.session_id = 0
        self.cams: dict[int, CameraUnitState] = {
            1: CameraUnitState(cam_id=1, default_port=0),
            2: CameraUnitState(cam_id=2, default_port=1),
        }

        self.frame_count = 0
        self.camera_error: str | None = None

        # Thông báo kết quả cổng & cảnh báo an ninh khi lệch mặt lúc ra
        self.feedback_seq = 0
        self.gate_feedback: dict | None = None
        self.security_alert: dict | None = None
        self.alert_resolving = False

        self._reset_session_state_locked()

    def load_ai_models(self) -> None:
        if not PLATE_MODEL_PATH.is_file():
            raise RuntimeError(f"Không tìm thấy model biển số: {PLATE_MODEL_PATH}")
        if not CHAR_MODEL_PATH.is_file():
            raise RuntimeError(f"Không tìm thấy model ký tự: {CHAR_MODEL_PATH}")
        plate_model = YOLO(str(PLATE_MODEL_PATH))
        char_model = YOLO(str(CHAR_MODEL_PATH))
        face_service = FaceService()
        with self.lock:
            self.plate_model = plate_model
            self.char_model = char_model
            self.face_service = face_service
            self.models_ready = True

    def _set_feedback_locked(self, fb_type: str, message: str) -> None:
        self.feedback_seq += 1
        self.gate_feedback = {
            "seq": self.feedback_seq,
            "type": fb_type,
            "message": message,
            "expires_at": time.monotonic() + 3.0,
        }

    def _reset_session_state_locked(self) -> None:
        for cam in self.cams.values():
            cam.reset_tracking()
        self.recent_confirms: dict[str, float] = {}
        self.plates_must_leave: set[str] = set()
        self.plate_last_seen_global: dict[str, float] = {}
        self.committing_plates = set()
        self.alert_resolving = False
        self.latched: dict | None = None
        self.face_window_start: float | None = None
        self.best_face: tuple[float, float, object, tuple, float] | None = None

    def _lock_plate_cooldown_locked(self, plate_key: str, direction: str, now: float) -> None:
        same_dir_token = f"{plate_key}:{direction}"
        opposite_dir = "OUT" if direction == "IN" else "IN"
        opp_dir_token = f"{plate_key}:{opposite_dir}"
        self.recent_confirms[same_dir_token] = now + PLATE_COOLDOWN_SECONDS
        self.recent_confirms[opp_dir_token] = max(
            self.recent_confirms.get(opp_dir_token, 0.0),
            now + CROSS_DIRECTION_COOLDOWN_SECONDS,
        )
        self.plates_must_leave.add(plate_key)
        self.plate_last_seen_global[plate_key] = now

    # -------------------------------------------------------------- database
    def _set_db_status(self, ready: bool, error: str | None) -> None:
        with self.lock:
            self.database_ready = ready
            self.database_error = error

    def _bump_version(self) -> None:
        with self.lock:
            self.records_version += 1
            self.overview_cache.clear()
            self.overview_summary_cache.clear()
            self.session_case_cache.clear()

    def get_cached_overview(
        self,
        q: str,
        status: str,
        limit: int | None = None,
        page: int = 1,
        page_size: int = 10,
        include_records: bool = True,
        include_revenue: bool | None = None,
        sort_by: str = "",
        thumbnails: bool = False,
    ) -> dict | None:
        effective_include_revenue = (
            bool(include_revenue) if include_revenue is not None else (not include_records)
        )
        safe_sort = sort_by.strip() if sort_by else ""
        today_str = now_vn().strftime("%Y-%m-%d")
        with self.lock:
            if self.overview_cache_date != today_str:
                self.overview_cache.clear()
                self.overview_summary_cache.clear()
                self.overview_cache_date = today_str
            ver = self.records_version
            key = (
                today_str,
                ver,
                q.strip(),
                status.strip(),
                safe_sort,
                limit,
                int(page),
                int(page_size),
                bool(include_records),
                bool(thumbnails),
            )
            cached = self.overview_cache.get(key)
            summary_key = (today_str, ver)
            cached_summary = self.overview_summary_cache.get(summary_key)

        cached_stats = cached_summary.get("stats") if cached_summary else None
        cached_revenue = cached_summary.get("revenue") if cached_summary else None

        if cached is not None:
            if not effective_include_revenue or cached.get("revenue") is not None:
                return cached
            if cached_revenue is not None:
                return {**cached, "revenue": cached_revenue}

        need_stats = cached_stats is None
        need_revenue = effective_include_revenue and (cached_revenue is None)

        if not include_records and not need_stats and not need_revenue:
            return {
                "stats": cached_stats,
                "revenue": cached_revenue,
                "matched": 0,
                "page": 1,
                "records": [],
            }

        overview = self.warm_mirror.query_overview(
            q,
            status,
            limit=limit,
            page=page,
            page_size=page_size,
            include_records=include_records,
            include_stats=need_stats,
            include_revenue=need_revenue,
            sort_by=safe_sort,
            thumbnails=bool(thumbnails),
        )
        if overview is None:
            overview = fetch_overview(
                q,
                status,
                limit=limit,
                page=page,
                page_size=page_size,
                include_records=include_records,
                include_stats=need_stats,
                include_revenue=need_revenue,
                known_stats=cached_stats,
                sort_by=safe_sort,
                thumbnails=bool(thumbnails),
            )

        # Luôn gắn stats & revenue đã có trong cache trước khi return (kể cả khi records_version vừa tăng giữa chừng)
        if overview.get("stats") is None and cached_stats is not None:
            overview["stats"] = cached_stats
        if overview.get("revenue") is None and cached_revenue is not None:
            overview["revenue"] = cached_revenue

        with self.lock:
            if self.records_version == ver and self.overview_cache_date == today_str:
                merged_summary = dict(
                    self.overview_summary_cache.get(summary_key)
                    or {"stats": None, "revenue": None}
                )
                if overview.get("stats") is not None:
                    merged_summary["stats"] = overview["stats"]
                if overview.get("revenue") is not None:
                    merged_summary["revenue"] = overview["revenue"]
                if merged_summary["stats"] is not None or merged_summary["revenue"] is not None:
                    self.overview_summary_cache[summary_key] = merged_summary

                if len(self.overview_cache) >= OVERVIEW_CACHE_MAX_SIZE:
                    oldest_key = next(iter(self.overview_cache))
                    self.overview_cache.pop(oldest_key, None)
                self.overview_cache[key] = overview
        return overview

    def get_cached_session_case(self, record_id: int) -> dict | None:
        rec_id = int(record_id)
        with self.lock:
            ver = self.records_version
            cache_key = (ver, rec_id)
            cached_case = self.session_case_cache.get(cache_key)
        if cached_case is not None:
            return cached_case

        handled_in_ram, case_data = self.warm_mirror.get_session_case(rec_id)
        if not handled_in_ram:
            case_data = fetch_parking_session_case(rec_id)
        if case_data is not None:
            with self.lock:
                if self.records_version == ver:
                    if len(self.session_case_cache) >= SESSION_CASE_CACHE_MAX_SIZE:
                        oldest_key = next(iter(self.session_case_cache))
                        self.session_case_cache.pop(oldest_key, None)
                    self.session_case_cache[cache_key] = case_data
        return case_data

    def connect_database(self) -> None:
        try:
            initialize_database(warm_mirror=self.warm_mirror)
        except (DatabaseConfigurationError, DatabaseOperationError) as error:
            self._set_db_status(False, str(error))
            raise
        with self.lock:
            self.last_committed_event = None
        self._set_db_status(True, None)
        self._bump_version()

    def _store_record(self, record: dict) -> bool:
        inserted_to_db = False
        new_id = None
        with self.db_write_lock:
            try:
                new_id, match_score = insert_plate_record(record)
                if match_score is not None:
                    record["face_match_score"] = match_score
                if new_id is not None:
                    self.warm_mirror.apply_inserted_record(int(new_id), record)
                self._set_db_status(True, None)
                inserted_to_db = True
            except (DatabaseConfigurationError, DatabaseOperationError) as error:
                self._set_db_status(False, str(error))
                print(f"[WARN] Không thể ghi bản ghi vào MySQL: {error}")

            if inserted_to_db:
                self._bump_version()
                if new_id is not None:
                    snap = self.warm_mirror.get_latest_commit_snapshot(
                        int(new_id), thumbnails=True
                    )
                    if snap is not None:
                        with self.lock:
                            self.last_committed_event = {
                                "version": self.records_version,
                                **snap,
                            }
        return inserted_to_db

    def _db_reconnect_loop(self) -> None:
        last_retry = time.monotonic()
        while not self.writer_stop.wait(timeout=1.0):
            with self.lock:
                ready = self.database_ready
            now = time.monotonic()
            if not ready and now - last_retry >= DB_RETRY_SECONDS:
                last_retry = now
                try:
                    self.connect_database()
                    print("[DB] Đã kết nối lại MySQL thành công.")
                except (DatabaseConfigurationError, DatabaseOperationError):
                    pass

    def start_db_writer(self) -> None:
        self.writer_stop.clear()
        self.writer_thread = threading.Thread(
            target=self._db_reconnect_loop, daemon=True
        )
        self.writer_thread.start()

    def stop_db_writer(self, timeout: float = 15.0) -> None:
        self.writer_stop.set()
        try:
            self.commit_executor.shutdown(wait=True)
        except Exception:
            pass
        if self.writer_thread is not None and self.writer_thread.is_alive():
            self.writer_thread.join(timeout=timeout)

    # ------------------------------------------------- Latch & Security Alert APIs
    def cancel_latch(self) -> dict:
        with self.lock:
            self._clear_latch_locked()
            for cam in self.cams.values():
                cam.observations.clear()
        return {"status": "cancelled", "camera_status": self.get_status_payload()}

    def resolve_security_alert(self, approve: bool) -> dict:
        if self.writer_stop.is_set():
            return {"status": "none", "message": ""}
        record_to_save = None
        plate_key = ""
        plate_number = ""
        direction = "OUT"
        rejected_msg = None
        with self.lock:
            alert = self.security_alert
            if alert is None or self.alert_resolving:
                return {"status": "none", "message": ""}
            plate_key = alert.get("plate_key", "")
            plate_number = alert["record"].get("plate_number", "")
            direction = alert["record"].get("direction", "OUT")

            if approve:
                # Giữ nguyên security_alert cho đến khi _store_record() trả True; đặt cờ alert_resolving chống bấm/quét trùng
                self.alert_resolving = True
                prev_ver = self.records_version
                record_to_save = dict(alert["record"])
            else:
                self.security_alert = None
                self.alert_resolving = False
                rejected_msg = f"XE {plate_number} RA BÃI BỊ TỪ CHỐI"
                if plate_key:
                    self.recent_confirms.pop(f"{plate_key}:OUT", None)
                for cam in self.cams.values():
                    cam.observations.clear()
                self._set_feedback_locked("error", rejected_msg)

        if rejected_msg is not None:
            return {
                "status": "rejected",
                "message": rejected_msg,
                "type": "error",
                "camera_status": self.get_status_payload(),
            }

        if record_to_save is not None:
            saved = False
            try:
                saved = self._store_record(record_to_save)
            finally:
                with self.lock:
                    self.alert_resolving = False

            now = time.monotonic()
            if not saved:
                err_msg = f"Chưa lưu được lượt xe {plate_number} vào CSDL, vui lòng thử lại"
                with self.lock:
                    # Giữ nguyên self.security_alert để bảo vệ có thể bấm duyệt lại ngay khi MySQL phục hồi
                    self._set_feedback_locked("error", err_msg)
                return {
                    "status": "db_error",
                    "message": err_msg,
                    "type": "error",
                    "camera_status": self.get_status_payload(),
                }

            msg = f"XE {plate_number} RA BÃI ĐƯỢC DUYỆT"
            _save_snapshot_to_disk(
                "plate",
                record_to_save["plate_number"],
                record_to_save.get("plate_image"),
            )
            _save_snapshot_to_disk(
                "face",
                record_to_save["plate_number"],
                record_to_save.get("face_image"),
            )
            with self.lock:
                self.security_alert = None
                if plate_key:
                    self._lock_plate_cooldown_locked(plate_key, direction, now)
                self._set_feedback_locked("warn", msg)
            return {
                "status": "approved",
                "message": msg,
                "type": "warn",
                "camera_status": self.get_status_payload(known_version=prev_ver),
            }
        return {"status": "none", "message": ""}

    # ------------------------------------------------- Camera độc lập (bật/tắt riêng)
    def _refresh_running_locked(self) -> None:
        self.running = any(c.active for c in self.cams.values())

    def _clear_latch_locked(self) -> None:
        self.latched = None
        self.face_window_start = None
        self.best_face = None

    def start_camera(self, cam_id: int) -> str:
        """Đăng ký bật riêng 1 camera WebRTC trình duyệt (Cam 1 hoặc Cam 2)."""
        if cam_id not in self.cams:
            raise ValueError("Camera ID phải là 1 hoặc 2.")

        with self.control_lock:
            with self.lock:
                cam = self.cams[cam_id]
                was_running = self.running
                if not was_running:
                    self.session_id += 1
                    self.frame_count = 0
                    self.security_alert = None
                    self._reset_session_state_locked()
                else:
                    self._clear_latch_locked()
                    for c in self.cams.values():
                        c.observations.clear()

                cam.device_index = cam_id - 1
                cam.mode = "browser"
                cam.active = True
                cam.clear_display()
                cam.reset_tracking()
                self.camera_error = None
                self._refresh_running_locked()
                return cam.mode

    def stop_camera(self, cam_id: int) -> None:
        """Tắt riêng 1 camera; camera còn lại (nếu đang bật) vẫn tiếp tục hoạt động."""
        if cam_id not in self.cams:
            return
        with self.control_lock:
            with self.lock:
                self._deactivate_cam_locked(cam_id)

    def _deactivate_cam_locked(self, cam_id: int, error: str | None = None) -> None:
        """Tắt camera trong khi đang giữ `self.lock`."""
        cam = self.cams[cam_id]
        if not cam.active:
            return
        cam.active = False
        cam.mode = None
        cam.clear_display()
        cam.reset_tracking()
        self._clear_latch_locked()
        if error:
            self.camera_error = error
        self._refresh_running_locked()
        if not self.running:
            self.session_id += 1
            self.security_alert = None
            self._reset_session_state_locked()

    def stop_cameras(self) -> None:
        for cam_id in (1, 2):
            self.stop_camera(cam_id)
        with self.infer_lock:
            pass

    @staticmethod
    def _decode_b64_frame(data_str: str | None):
        if not data_str or len(data_str) > MAX_BROWSER_FRAME_B64_CHARS:
            return None
        try:
            raw_b64 = data_str.split(",", 1)[1] if "," in data_str else data_str
            buf = np.frombuffer(base64.b64decode(raw_b64), dtype=np.uint8)
            if buf.size == 0:
                return None
            return cv2.imdecode(buf, cv2.IMREAD_COLOR)
        except Exception:
            return None

    def ingest_browser_frames(
        self,
        cam1_b64: str | None,
        cam2_b64: str | None,
        known_version: int = -1,
    ) -> dict:
        if self.writer_stop.is_set():
            return {"active": False}
        with self.lock:
            b1 = self.cams[1].active and self.cams[1].mode == "browser"
            b2 = self.cams[2].active and self.cams[2].mode == "browser"
            if not (b1 or b2):
                return {"active": False}
            session_id = self.session_id

        frame1 = self._decode_b64_frame(cam1_b64) if b1 else None
        if b1 and b2 and cam1_b64 and cam2_b64 and cam2_b64 == cam1_b64:
            frame2 = None
        else:
            frame2 = self._decode_b64_frame(cam2_b64) if b2 else None
        if frame1 is None and frame2 is None:
            return {"active": True, "processed": False}

        if not self.infer_lock.acquire(blocking=False):
            with self.lock:
                b1_boxes = self.cams[1].latest_boxes if b1 else None
                b2_boxes = self.cams[2].latest_boxes if b2 else None
            return {
                "active": True,
                "processed": False,
                "cam1_boxes": b1_boxes,
                "cam2_boxes": b2_boxes,
                "status": self.get_status_payload(known_version=known_version),
            }
        try:
            self._process_dual_frames(session_id, frame1, frame2)
            with self.lock:
                b1_boxes = self.cams[1].latest_boxes if b1 else None
                b2_boxes = self.cams[2].latest_boxes if b2 else None
        except Exception as error:  # noqa: BLE001
            print(f"[WARN] Lỗi xử lý AI khung hình trình duyệt: {error}")
            return {"active": True, "processed": False, "error": str(error)}
        finally:
            self.infer_lock.release()

        return {
            "active": True,
            "processed": True,
            "cam1_boxes": b1_boxes,
            "cam2_boxes": b2_boxes,
            "status": self.get_status_payload(known_version=known_version),
        }

    def _analyze_single_cam_frame(
        self,
        frame,
        run_face_idle: bool,
        is_required_face_cam: bool,
        skip_plate_ocr: bool = False,
        precomputed_plate_result=None,
    ):
        if (
            not skip_plate_ocr
            and self.plate_model is not None
            and self.char_model is not None
        ):
            if precomputed_plate_result is not None:
                (
                    plate_present,
                    readings,
                    plate_boxes,
                    plate_crops,
                    reading_confs,
                ) = _extract_plates_from_result(
                    frame, precomputed_plate_result, self.char_model
                )
            else:
                single_res = self.plate_model.predict(
                    frame,
                    conf=CONF_PLATE,
                    iou=0.5,
                    imgsz=PLATE_IMGSZ,
                    verbose=False,
                    **_yolo_kwargs(),
                )[0]
                (
                    plate_present,
                    readings,
                    plate_boxes,
                    plate_crops,
                    reading_confs,
                ) = _extract_plates_from_result(frame, single_res, self.char_model)
        else:
            plate_present, readings, plate_boxes, plate_crops, reading_confs = (
                False,
                {},
                [],
                {},
                {},
            )

        faces: list[FaceData] = []
        if self.face_service is not None and (
            plate_present or is_required_face_cam or run_face_idle
        ):
            faces = self.face_service.detect_from_bgr(frame)

        height, width = frame.shape[:2]
        face_boxes = [
            {
                "x1": round(f.box[0] / width, 4),
                "y1": round(f.box[1] / height, 4),
                "x2": round(f.box[2] / width, 4),
                "y2": round(f.box[3] / height, 4),
                "label": f"Mặt {idx} ({f.confidence:.0%})",
            }
            for idx, f in enumerate(faces, start=1)
        ]
        overlay_boxes = {"plates": plate_boxes, "faces": face_boxes}

        return (
            plate_present,
            readings,
            reading_confs,
            plate_crops,
            faces,
            overlay_boxes,
            skip_plate_ocr,
        )

    def _process_dual_frames(
        self, session_id: int, frame1, frame2
    ) -> None:
        with self.lock:
            if self.session_id != session_id:
                return
            if self.security_alert is not None or self.alert_resolving:
                return
            current_frame_idx = self.frame_count
            required_face_cam = (
                self.latched["required_face_cam"] if self.latched is not None else None
            )
            latched_plate_cam = (
                self.latched["plate_cam"] if self.latched is not None else None
            )
            active1 = self.cams[1].active
            active2 = self.cams[2].active
            cam1_has_plate = bool(
                self.cams[1].plate_in_view or self.cams[1].observations
            )
            cam2_has_plate = bool(
                self.cams[2].plate_in_view or self.cams[2].observations
            )

        dual_cam_mode = bool(active1 and active2)
        run_face_idle = current_frame_idx % FACE_IDLE_EVERY_N_FRAMES == 0

        # Phối hợp thông minh 2 Cam: khi 1 cam đang thấy biển số còn cam đối diện chưa có biển số,
        # ưu tiên quét sẵn MTCNN liên tục ở cam đối diện và giảm quét biển số dư thừa ở cam đó
        prioritize_face_1 = bool(
            dual_cam_mode
            and required_face_cam is None
            and cam2_has_plate
            and not cam1_has_plate
        )
        prioritize_face_2 = bool(
            dual_cam_mode
            and required_face_cam is None
            and cam1_has_plate
            and not cam2_has_plate
        )

        skip_plate_1 = bool(
            dual_cam_mode
            and (
                (
                    required_face_cam is not None
                    and (
                        required_face_cam == 1
                        or (latched_plate_cam == 1 and current_frame_idx % 2 == 1)
                    )
                )
                or (prioritize_face_1 and current_frame_idx % 3 != 0)
            )
        )
        skip_plate_2 = bool(
            dual_cam_mode
            and (
                (
                    required_face_cam is not None
                    and (
                        required_face_cam == 2
                        or (latched_plate_cam == 2 and current_frame_idx % 2 == 1)
                    )
                )
                or (prioritize_face_2 and current_frame_idx % 3 != 0)
            )
        )

        need_plate_1 = bool(
            active1
            and frame1 is not None
            and not skip_plate_1
            and self.plate_model is not None
            and self.char_model is not None
        )
        need_plate_2 = bool(
            active2
            and frame2 is not None
            and not skip_plate_2
            and self.plate_model is not None
            and self.char_model is not None
        )

        pre_plate_1 = None
        pre_plate_2 = None
        if need_plate_1 and need_plate_2:
            batch_results = self.plate_model.predict(
                [frame1, frame2],
                conf=CONF_PLATE,
                iou=0.5,
                imgsz=PLATE_IMGSZ,
                verbose=False,
                **_yolo_kwargs(),
            )
            pre_plate_1, pre_plate_2 = batch_results[0], batch_results[1]

        res1 = (
            self._analyze_single_cam_frame(
                frame1,
                (run_face_idle or prioritize_face_1) and required_face_cam is None,
                required_face_cam == 1 or not dual_cam_mode,
                skip_plate_ocr=skip_plate_1,
                precomputed_plate_result=pre_plate_1,
            )
            if (active1 and frame1 is not None)
            else None
        )
        res2 = (
            self._analyze_single_cam_frame(
                frame2,
                (run_face_idle or prioritize_face_2) and required_face_cam is None,
                required_face_cam == 2 or not dual_cam_mode,
                skip_plate_ocr=skip_plate_2,
                precomputed_plate_result=pre_plate_2,
            )
            if (active2 and frame2 is not None)
            else None
        )

        # Nếu Cam A vừa mới phát hiện biển số ngay trong chính frame này mà Cam B chưa chạy MTCNN ở nhịp lẻ,
        # quét bổ sung MTCNN ngay lập tức trên Cam B để sẵn sàng chốt mặt tức thì ở frame kế tiếp / hiện tại
        if (
            dual_cam_mode
            and required_face_cam is None
            and self.face_service is not None
        ):
            if (
                res1 is not None
                and res1[0]
                and res2 is not None
                and not res2[0]
                and not res2[4]
                and not (run_face_idle or prioritize_face_2)
                and frame2 is not None
            ):
                extra_faces_2 = self.face_service.detect_from_bgr(frame2)
                h2, w2 = frame2.shape[:2]
                res2 = (
                    res2[0],
                    res2[1],
                    res2[2],
                    res2[3],
                    extra_faces_2,
                    {
                        "plates": res2[5]["plates"],
                        "faces": [
                            {
                                "x1": round(f.box[0] / w2, 4),
                                "y1": round(f.box[1] / h2, 4),
                                "x2": round(f.box[2] / w2, 4),
                                "y2": round(f.box[3] / h2, 4),
                                "label": f"Mặt {idx} ({f.confidence:.0%})",
                            }
                            for idx, f in enumerate(extra_faces_2, start=1)
                        ],
                    },
                    res2[6],
                )
            elif (
                res2 is not None
                and res2[0]
                and res1 is not None
                and not res1[0]
                and not res1[4]
                and not (run_face_idle or prioritize_face_1)
                and frame1 is not None
            ):
                extra_faces_1 = self.face_service.detect_from_bgr(frame1)
                h1, w1 = frame1.shape[:2]
                res1 = (
                    res1[0],
                    res1[1],
                    res1[2],
                    res1[3],
                    extra_faces_1,
                    {
                        "plates": res1[5]["plates"],
                        "faces": [
                            {
                                "x1": round(f.box[0] / w1, 4),
                                "y1": round(f.box[1] / h1, 4),
                                "x2": round(f.box[2] / w1, 4),
                                "y2": round(f.box[3] / h1, 4),
                                "label": f"Mặt {idx} ({f.confidence:.0%})",
                            }
                            for idx, f in enumerate(extra_faces_1, start=1)
                        ],
                    },
                    res1[6],
                )

        now = time.monotonic()
        commit_pair = None

        with self.lock:
            if self.session_id != session_id:
                return

            self.recent_confirms = {
                token: exp for token, exp in self.recent_confirms.items() if exp > now
            }

            for cam_id, res, raw_frame in ((1, res1, frame1), (2, res2, frame2)):
                if res is None:
                    continue
                (
                    plate_present,
                    readings,
                    reading_confs,
                    plate_crops,
                    faces,
                    overlay_boxes,
                    skipped_plate_ocr,
                ) = res
                cam = self.cams[cam_id]
                if plate_crops:
                    for p_key, (p_sharp, p_url) in plate_crops.items():
                        prev = cam.plate_crops.get(p_key)
                        if prev is None or p_sharp >= prev[0]:
                            if (
                                p_key not in cam.plate_crops
                                and len(cam.plate_crops) >= MAX_PLATE_CROPS_PER_CAM
                            ):
                                oldest_crop_key = next(iter(cam.plate_crops))
                                cam.plate_crops.pop(oldest_crop_key, None)
                            cam.plate_crops[p_key] = (p_sharp, p_url)

                while (
                    cam.observations
                    and now - cam.observations[0][0] > VOTE_WINDOW_SECONDS
                ):
                    cam.observations.popleft()

                if not skipped_plate_ocr:
                    if plate_present:
                        cam.last_plate_seen = now
                    elif (
                        cam.last_plate_seen is not None
                        and now - cam.last_plate_seen >= PLATE_LOST_RESET_SECONDS
                    ):
                        cam.observations.clear()
                        cam.last_plate_seen = None

                    if (
                        len(readings) == 1
                        and now - cam.last_sample_time >= VOTE_SAMPLE_INTERVAL_SECONDS
                    ):
                        key, display = next(iter(readings.items()))
                        avg_conf = reading_confs.get(key, 0.0)
                        self.plate_last_seen_global[key] = now
                        if (
                            key not in self.plates_must_leave
                            and key not in self.committing_plates
                        ):
                            cam.observations.append((now, key, display, avg_conf))
                            cam.last_sample_time = now
                    elif readings:
                        for r_key in readings:
                            self.plate_last_seen_global[r_key] = now

                while (
                    cam.recent_faces
                    and now - cam.recent_faces[0][0] > FACE_RECENT_BUFFER_SECONDS
                ):
                    cam.recent_faces.popleft()

                valid_faces = [
                    f for f in faces if f.confidence >= FACE_MIN_CONFIDENCE
                ]
                if valid_faces and raw_frame is not None:
                    scored_faces = [
                        (*_face_score(f, raw_frame), f) for f in valid_faces
                    ]
                    best_score, best_sharpness, best_in_frame = max(
                        scored_faces,
                        key=lambda item: _face_candidate_rank(item[0], item[1]),
                    )
                    cam.recent_faces.append(
                        (
                            now,
                            best_score,
                            best_in_frame.confidence,
                            raw_frame,
                            best_in_frame.box,
                            best_sharpness,
                        )
                    )

                if not cam.active:
                    continue
                if not skipped_plate_ocr:
                    cam.ambiguous_frame = len(readings) > 1
                    cam.plate_in_view = plate_present
                    cam.current_plates = list(readings.values())
                else:
                    # Giữ nguyên current_plates, plate_in_view và boxes biển số của khung trước để không nhấp nháy badge Biển:
                    overlay_boxes = {
                        "plates": cam.latest_boxes.get("plates", []),
                        "faces": overlay_boxes.get("faces", []),
                    }
                cam.current_faces = [f.confidence for f in faces]
                cam.latest_boxes = overlay_boxes

            for pk in list(self.plates_must_leave):
                if now - self.plate_last_seen_global.get(pk, 0.0) >= PLATE_LOST_RESET_SECONDS:
                    self.plates_must_leave.discard(pk)
                    self.plate_last_seen_global.pop(pk, None)

            confirmed_candidates: dict[int, str] = {}
            if (
                self.security_alert is None
                and not self.alert_resolving
                and self.latched is None
            ):
                for cid in (1, 2):
                    v_check = get_vote_result(self.cams[cid].observations)
                    if is_vote_confirmed(v_check, self.cams[cid].observations):
                        cand_key, cand_display, _, _, _ = v_check
                        if (
                            cand_key in self.plates_must_leave
                            or cand_key in self.committing_plates
                            or (
                                f"{cand_key}:IN" in self.recent_confirms
                                and f"{cand_key}:OUT" in self.recent_confirms
                            )
                        ):
                            self.cams[cid].observations.clear()
                            continue
                        confirmed_candidates[cid] = cand_display

        active_session_map: dict[str, tuple[dict | None, bool]] = {}
        for cand_plate in set(confirmed_candidates.values()):
            active_session_map[cand_plate] = self._get_active_parking_session(cand_plate)

        with self.lock:
            if self.session_id != session_id:
                return
            dual_cam_mode = bool(self.cams[1].active and self.cams[2].active)

            if self.security_alert is None and not self.alert_resolving:
                if self.latched is None:
                    active_cam_ids = [cid for cid in (2, 1) if self.cams[cid].active]
                    for plate_cam_id in active_cam_ids:
                        cam = self.cams[plate_cam_id]
                        vote = get_vote_result(cam.observations)
                        if not is_vote_confirmed(vote, cam.observations):
                            continue

                        key, display, vote_count, vote_share, sample_count = vote
                        active_session, db_ok = active_session_map.get(
                            display, (None, True)
                        )
                        if not db_ok:
                            cam.observations.clear()
                            self._set_feedback_locked(
                                "error",
                                f"LỖI KẾT NỐI CSDL — TẠM HOÃN XÁC THỰC XE {display}",
                            )
                            continue

                        direction = "OUT" if active_session is not None else "IN"
                        target_face_cam_id = (
                            (3 - plate_cam_id) if dual_cam_mode else plate_cam_id
                        )

                        cooldown_token = f"{key}:{direction}"
                        if (
                            key in self.plates_must_leave
                            or key in self.committing_plates
                            or cooldown_token in self.recent_confirms
                        ):
                            cam.observations.clear()
                            continue

                        best_plate_crop = cam.plate_crops.get(key)
                        self.latched = {
                            "direction": direction,
                            "plate_key": key,
                            "plate_number": display,
                            "plate_image": best_plate_crop[1] if best_plate_crop else None,
                            "vote_count": vote_count,
                            "sample_count": sample_count,
                            "consensus_rate": round(vote_share, 4),
                            "plate_cam": plate_cam_id,
                            "required_face_cam": target_face_cam_id,
                            "latched_at": now,
                            "active_session": active_session,
                        }
                        self.face_window_start = None
                        self.best_face = None
                        cam.observations.clear()
                        cam.plate_crops.clear()

                        opp_cam = self.cams[target_face_cam_id]
                        while (
                            opp_cam.recent_faces
                            and now - opp_cam.recent_faces[0][0] > FACE_PRE_LATCH_LOOKBACK_SECONDS
                        ):
                            opp_cam.recent_faces.popleft()
                        if opp_cam.recent_faces:
                            best_recent = max(
                                opp_cam.recent_faces,
                                key=lambda item: _face_candidate_rank(item[1], item[5]),
                            )
                            self.face_window_start = opp_cam.recent_faces[0][0]
                            self.best_face = (
                                best_recent[1],
                                best_recent[2],
                                best_recent[3],
                                best_recent[4],
                                best_recent[5],
                            )
                        break

                if self.latched is not None:
                    elapsed_latch = now - self.latched["latched_at"]
                    plate_cam_obj = self.cams[self.latched["plate_cam"]]
                    swapped_plate = any(
                        _clean_plate_key(p) != self.latched["plate_key"]
                        for p in plate_cam_obj.current_plates
                    )
                    if swapped_plate:
                        dir_text = "VÀO BÃI" if self.latched["direction"] == "IN" else "RA BÃI"
                        self._set_feedback_locked(
                            "warn",
                            f"XE {self.latched['plate_number']} {dir_text} HỦY LƯU HỜ (ĐÃ ĐỔI XE MỚI)",
                        )
                        self._clear_latch_locked()
                    elif elapsed_latch > LATCH_TIMEOUT_SECONDS:
                        dir_text = "VÀO BÃI" if self.latched["direction"] == "IN" else "RA BÃI"
                        if (
                            self.best_face is not None
                            and self.best_face[4] < FACE_FLOOR_SHARPNESS
                        ):
                            reason = "KHUÔN MẶT BỊ MỜ, VUI LÒNG QUÉT LẠI"
                        else:
                            reason = "THIẾU KHUÔN MẶT"
                        self._set_feedback_locked(
                            "warn",
                            f"XE {self.latched['plate_number']} {dir_text} HỦY LƯU HỜ ({reason})",
                        )
                        self._clear_latch_locked()
                    else:
                        req_cam_id = self.latched["required_face_cam"]
                        req_cam = self.cams[req_cam_id]
                        latched_at = self.latched["latched_at"]
                        if req_cam.recent_faces:
                            if self.face_window_start is None:
                                self.face_window_start = now
                            for f_ts, f_score, f_conf, f_frame, f_box, f_sharp in req_cam.recent_faces:
                                if f_ts < latched_at - FACE_PRE_LATCH_LOOKBACK_SECONDS:
                                    continue
                                if self.best_face is None or _face_candidate_rank(
                                    f_score, f_sharp
                                ) > _face_candidate_rank(
                                    self.best_face[0], self.best_face[4]
                                ):
                                    self.best_face = (f_score, f_conf, f_frame, f_box, f_sharp)

                        face_wait_elapsed = (
                            now - self.face_window_start
                            if self.face_window_start is not None
                            else 0.0
                        )
                        is_instant_sharp = (
                            self.best_face is not None
                            and self.best_face[1] >= FACE_INSTANT_CONFIDENCE
                            and self.best_face[4] >= FACE_INSTANT_SHARPNESS
                        )
                        is_sharp_enough = (
                            self.best_face is not None
                            and (
                                is_instant_sharp
                                or (
                                    face_wait_elapsed >= FACE_SAMPLE_WINDOW_SECONDS
                                    and self.best_face[4] >= FACE_MIN_SHARPNESS
                                )
                                or (
                                    face_wait_elapsed >= FACE_MAX_SHARPNESS_WAIT_SECONDS
                                    and self.best_face[4] >= FACE_FLOOR_SHARPNESS
                                )
                            )
                        )
                        if (
                            self.best_face is not None
                            and self.face_window_start is not None
                            and is_sharp_enough
                        ):
                            latched_info = self.latched
                            best_face = self.best_face

                            commit_pair = (
                                {
                                    "_session_id": session_id,
                                    "_plate_key": latched_info["plate_key"],
                                    "_active_session": latched_info.get("active_session"),
                                    "plate_number": latched_info["plate_number"],
                                    "plate_image": latched_info.get("plate_image"),
                                    "direction": latched_info["direction"],
                                    "parking_status": (
                                        "IN_PARKING"
                                        if latched_info["direction"] == "IN"
                                        else "EXITED"
                                    ),
                                    "fee_amount": (
                                        PARKING_FEE_VND
                                        if latched_info["direction"] == "IN"
                                        else 0
                                    ),
                                    "recognized_at": now_vn(),
                                    "vote_count": latched_info["vote_count"],
                                    "sample_count": latched_info["sample_count"],
                                    "consensus_rate": latched_info["consensus_rate"],
                                    "face_detected": True,
                                    "face_confidence": best_face[1],
                                    "camera_index": self.cams[
                                        latched_info["plate_cam"]
                                    ].device_index,
                                },
                                best_face,
                            )
                            self._clear_latch_locked()
                            req_cam.recent_faces.clear()

            self.frame_count += 1

        if commit_pair is not None:
            self._commit_latched_pair(*commit_pair)

    def _get_active_parking_session(
        self, plate_number: str
    ) -> tuple[dict | None, bool]:
        """Trả về (active_session, db_ok). Đọc tức thì 0 ms từ WarmDatabaseMirror khi sẵn sàng."""
        with self.lock:
            db_ready = self.database_ready
        if not db_ready:
            return None, False
        warm_ready, warm_sess = self.warm_mirror.find_active_session(plate_number)
        if warm_ready:
            return warm_sess, True
        try:
            return find_active_parking_session(plate_number), True
        except (DatabaseConfigurationError, DatabaseOperationError) as error:
            self._set_db_status(False, str(error))
            return None, False

    def _finalize_db_commit(
        self,
        record: dict,
        commit_session_id: int,
        plate_key: str,
        direction: str,
        plate: str,
        face_image: str | None,
        feedback_type: str,
        feedback_msg: str,
    ) -> None:
        try:
            # Luôn thực hiện ghi vào MySQL kể cả khi người dùng vừa bấm tắt camera hoặc server đang tắt
            saved = self._store_record(record)
            now = time.monotonic()
            if not saved:
                with self.lock:
                    if self.session_id != commit_session_id:
                        return
                    if plate_key:
                        self.recent_confirms.pop(f"{plate_key}:{direction}", None)
                        self.plates_must_leave.discard(plate_key)
                    for cam in self.cams.values():
                        cam.observations.clear()
                    self._set_feedback_locked(
                        "error",
                        f"Chưa lưu được lượt xe {plate} vào CSDL, vui lòng quét lại",
                    )
                return

            _save_snapshot_to_disk(
                "plate", record["plate_number"], record.get("plate_image")
            )
            _save_snapshot_to_disk("face", record["plate_number"], face_image)

            with self.lock:
                if self.session_id != commit_session_id:
                    return
                if plate_key:
                    self._lock_plate_cooldown_locked(plate_key, direction, now)
                self._set_feedback_locked(feedback_type, feedback_msg)
        finally:
            if plate_key:
                with self.lock:
                    self.committing_plates.discard(plate_key)

    def _commit_latched_pair(
        self, record: dict, best_face, async_db: bool = True
    ) -> None:
        """Trích xuất vector 512 chiều của Khuôn mặt chuẩn nhất từ Camera đối diện và:
        - Chặn cả chiều VÀO và RA nếu chưa trích xuất được vector đặc trưng khuôn mặt hợp lệ.
        - Nếu là chiều VÀO ('IN'): Lưu đồng thời (Biển số + Khuôn mặt + VÀO) vào MySQL.
        - Nếu là chiều RA ('OUT'): Đối chiếu Cosine giữa Khuôn mặt hiện tại với lượt VÀO;
          nếu Khớp >= 65% thì ghi vào MySQL, nếu Lệch < 65% thì bật Cảnh báo an ninh."""
        commit_session_id = record.pop("_session_id", self.session_id)
        plate_key = record.pop("_plate_key", "")
        cached_active_session = record.pop("_active_session", None)
        if self.writer_stop.is_set():
            return

        if self.face_service is None or not self.face_service.can_embed:
            with self.lock:
                if self.session_id == commit_session_id:
                    for cam in self.cams.values():
                        cam.observations.clear()
                    self._set_feedback_locked(
                        "error",
                        "Mô hình khuôn mặt chưa sẵn sàng, vui lòng đợi",
                    )
            return

        embedding = None
        face_image = None
        if best_face is not None:
            face_image = _crop_to_data_url(
                best_face[2], best_face[3], max_w=320, max_h=320, pad_ratio=0.22
            )
            try:
                embedding = self.face_service.embed_face(best_face[2], best_face[3])
            except Exception as error:  # noqa: BLE001
                print(f"[WARN] Không trích xuất được vector khuôn mặt: {error}")

        if not embedding:
            with self.lock:
                if self.session_id == commit_session_id:
                    for cam in self.cams.values():
                        cam.observations.clear()
                    self._set_feedback_locked(
                        "warn",
                        "Không lấy được đặc trưng khuôn mặt, vui lòng quét lại",
                    )
            return

        record["face_embedding"] = embedding
        record["face_image"] = face_image

        direction = record["direction"]
        plate = record["plate_number"]

        if direction == "OUT":
            active_sess = cached_active_session or {}
            prev_emb = active_sess.get("embedding")
            score_val = (
                max(-1.0, min(1.0, cosine_similarity(embedding, prev_emb)))
                if (embedding and prev_emb)
                else None
            )
            matched = bool(
                score_val is not None and score_val >= FACE_MATCH_THRESHOLD
            )
            record["entry_record_id"] = active_sess.get("id")
            record["face_match_score"] = score_val
            score_pct = (
                f"{max(0.0, float(score_val)):.0%}"
                if score_val is not None
                else "0%"
            )

            if not matched:
                with self.lock:
                    if self.session_id != commit_session_id:
                        return
                    self.security_alert = {
                        "plate_key": plate_key,
                        "plate_number": plate,
                        "entry_time": active_sess.get("recognized_at") or "-",
                        "match_score_pct": score_pct,
                        "record": record,
                    }
                return

            feedback_type = "success"
            feedback_msg = f"XE {plate} RA BÃI THÀNH CÔNG"
        else:
            feedback_type = "success"
            feedback_msg = f"XE {plate} VÀO BÃI THÀNH CÔNG"

        with self.lock:
            if self.session_id != commit_session_id:
                return
            if plate_key:
                self.committing_plates.add(plate_key)

        if async_db and not self.writer_stop.is_set():
            try:
                self.commit_executor.submit(
                    self._finalize_db_commit,
                    record,
                    commit_session_id,
                    plate_key,
                    direction,
                    plate,
                    face_image,
                    feedback_type,
                    feedback_msg,
                )
                return
            except RuntimeError:
                pass

        self._finalize_db_commit(
            record,
            commit_session_id,
            plate_key,
            direction,
            plate,
            face_image,
            feedback_type,
            feedback_msg,
        )

    def _init_db_bg(self) -> None:
        try:
            self.connect_database()
        except (DatabaseConfigurationError, DatabaseOperationError) as error:
            print(f"[WARN] Chưa kết nối được MySQL: {error}")
        self.start_db_writer()

    def _init_models_bg(self) -> None:
        try:
            self.load_ai_models()
        except Exception as error:  # noqa: BLE001
            print(f"[WARN] Không tải được mô hình AI: {error}")
            with self.lock:
                self.camera_error = f"Không tải được mô hình AI: {error}"

    def startup(self) -> None:
        # Khởi tạo kết nối MySQL và tải mô hình AI trên 2 luồng nền song song
        threading.Thread(target=self._init_db_bg, daemon=True).start()
        threading.Thread(target=self._init_models_bg, daemon=True).start()

    def get_status_payload(self, known_version: int = -1) -> dict:
        now = time.monotonic()
        with self.lock:
            cam1_status = _serialize_cam_unit(self.cams[1])
            cam2_status = _serialize_cam_unit(self.cams[2])

            latched_info = None
            if self.latched is not None:
                remaining = max(
                    0,
                    round(LATCH_TIMEOUT_SECONDS - (now - self.latched["latched_at"])),
                )
                latched_info = {
                    "direction": self.latched["direction"],
                    "plate_number": self.latched["plate_number"],
                    "plate_cam": self.latched["plate_cam"],
                    "required_face_cam": self.latched["required_face_cam"],
                    "remaining_seconds": remaining,
                    "sampling_face": self.face_window_start is not None,
                }

            alert_info = None
            if self.security_alert is not None:
                alert_info = {
                    "plate_number": self.security_alert["plate_number"],
                    "entry_time": self.security_alert["entry_time"],
                    "match_score_pct": self.security_alert["match_score_pct"],
                }

            if (
                self.gate_feedback is not None
                and now >= self.gate_feedback.get("expires_at", 0.0)
            ):
                self.gate_feedback = None

            payload = {
                "running": self.running,
                "committing": bool(self.committing_plates),
                "cam1": cam1_status,
                "cam2": cam2_status,
                "latched": latched_info,
                "security_alert": alert_info,
                "gate_feedback": self.gate_feedback,
                "ambiguous_frame": (
                    cam1_status["ambiguous_frame"] or cam2_status["ambiguous_frame"]
                ),
                "error": self.camera_error,
                "records_version": self.records_version,
                "database_ready": self.database_ready,
                "models_ready": self.models_ready,
                "face_match_threshold": FACE_MATCH_THRESHOLD,
            }
            if (
                known_version >= 0
                and self.last_committed_event is not None
                and int(self.last_committed_event.get("version", -1)) > int(known_version)
            ):
                payload["latest_commit"] = self.last_committed_event
            return payload


state = SystemState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    state.startup()
    try:
        yield
    finally:
        state.stop_cameras()
        state.stop_db_writer()


app = FastAPI(
    title="Hệ thống Nhận diện Khuôn mặt & Biển số xe AI (2 Camera)",
    lifespan=lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


class BrowserDualFrameRequest(BaseModel):
    cam1_image: str | None = None
    cam2_image: str | None = None
    known_version: int = -1


class ResolveAlertRequest(BaseModel):
    action: Literal["approve", "reject"]


NO_CACHE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/ui", methods=["GET", "HEAD"])
async def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"), headers=NO_CACHE_HEADERS)


@app.get("/styles.css")
async def serve_styles():
    return FileResponse(str(FRONTEND_DIR / "styles.css"), headers=NO_CACHE_HEADERS)


@app.get("/app.js")
async def serve_app_js():
    return FileResponse(str(FRONTEND_DIR / "app.js"), headers=NO_CACHE_HEADERS)


def _serialize_cam_unit(cam: CameraUnitState) -> dict:
    vote_info = None
    vote_res = get_vote_result(cam.observations)
    if vote_res is not None:
        _, display, vote_count, vote_share, sample_count = vote_res
        vote_info = {
            "candidate": display,
            "vote_count": vote_count,
            "sample_count": sample_count,
            "vote_share": vote_share,
        }
    return {
        "active": cam.active,
        "mode": cam.mode,
        "device_index": cam.device_index,
        "current_plates": list(cam.current_plates),
        "current_faces": list(cam.current_faces),
        "ambiguous_frame": cam.ambiguous_frame,
        "vote": vote_info,
    }


@app.get("/api/camera/status")
def get_camera_status(known_version: int = -1):
    return state.get_status_payload(known_version=known_version)


@app.post("/api/camera/cancel-latch")
def api_cancel_latch():
    return state.cancel_latch()


@app.post("/api/camera/resolve-alert")
def api_resolve_alert(req: ResolveAlertRequest):
    return state.resolve_security_alert(req.action == "approve")


@app.post("/api/camera/{cam_id}/start")
def api_start_single_camera(cam_id: int):
    if cam_id not in (1, 2):
        raise HTTPException(status_code=404, detail="Camera ID phải là 1 hoặc 2.")
    try:
        mode = state.start_camera(cam_id)
        return {
            "status": "started",
            "cam_id": cam_id,
            "mode": mode,
            "device_index": state.cams[cam_id].device_index,
        }
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/camera/{cam_id}/stop")
def api_stop_single_camera(cam_id: int):
    if cam_id not in (1, 2):
        raise HTTPException(status_code=404, detail="Camera ID phải là 1 hoặc 2.")
    state.stop_camera(cam_id)
    return {"status": "stopped", "cam_id": cam_id}


@app.post("/api/camera/browser-frame")
def api_browser_frame(req: BrowserDualFrameRequest):
    return state.ingest_browser_frames(
        req.cam1_image, req.cam2_image, known_version=req.known_version
    )


@app.post("/api/camera/stop")
def api_stop_cameras():
    state.stop_cameras()
    return {"status": "stopped"}


@app.get("/api/management/overview")
def get_management_overview(
    q: str = "",
    status: str = "all",
    limit: int | None = None,
    page: int = 1,
    page_size: int = 10,
    include_records: bool = True,
    include_revenue: bool | None = None,
    sort: str = "",
    thumbnails: bool = False,
):
    safe_limit = max(1, min(int(limit), 1000)) if limit is not None else None
    safe_page = max(1, int(page))
    safe_page_size = max(1, min(int(page_size), 200))
    safe_sort = sort if sort in ("mismatch_first", "matched_first") else ""

    with state.lock:
        ready = state.database_ready

    overview = None
    if ready:
        try:
            overview = state.get_cached_overview(
                q,
                status,
                limit=safe_limit,
                page=safe_page,
                page_size=safe_page_size,
                include_records=include_records,
                include_revenue=include_revenue,
                sort_by=safe_sort,
                thumbnails=thumbnails,
            )
        except (DatabaseConfigurationError, DatabaseOperationError) as error:
            state._set_db_status(False, str(error))

    with state.lock:
        return {
            "database_ready": state.database_ready,
            "database_error": state.database_error,
            "stats": overview["stats"] if overview else None,
            "revenue": overview["revenue"] if overview else None,
            "matched": overview["matched"] if overview else 0,
            "page": overview.get("page", safe_page) if overview else safe_page,
            "records": overview["records"] if overview else [],
            "records_version": state.records_version,
        }


@app.get("/api/management/record/{record_id}/images")
def get_record_full_images(record_id: int):
    try:
        handled, images = state.warm_mirror.get_record_images(record_id)
        if not handled:
            images = fetch_record_images(record_id)
        if images is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi.")
        state._set_db_status(True, None)
        return images
    except (DatabaseConfigurationError, DatabaseOperationError) as error:
        state._set_db_status(False, str(error))
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/management/session-case/{record_id}")
def get_parking_session_case(record_id: int):
    try:
        case_data = state.get_cached_session_case(record_id)
        if case_data is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi.")
        state._set_db_status(True, None)
        return case_data
    except (DatabaseConfigurationError, DatabaseOperationError) as error:
        state._set_db_status(False, str(error))
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.post("/api/management/reconnect")
def api_reconnect_database():
    try:
        state.connect_database()
        return {"status": "ok"}
    except (DatabaseConfigurationError, DatabaseOperationError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    default_host = "0.0.0.0" if os.getenv("SPACE_ID") else "127.0.0.1"
    default_port = "7860" if os.getenv("SPACE_ID") else "8000"
    host = os.getenv("APP_HOST", default_host)
    port = int(os.getenv("PORT", os.getenv("APP_PORT", default_port)))
    print(f"\n[SYS] Khoi dong He thong Nhan dien Khuon mat & Bien so xe (2 Camera) tai: http://{host}:{port}\n")
    uvicorn.run(app, host=host, port=port)
