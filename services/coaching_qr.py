"""The rotating QR that starts a joint visit.

The rep's phone shows ``dv1|session_id|visit_uuid|pharmacy_id|window|sig`` where window is the
30-second slot (epoch // 30) and sig the first 16 hex chars of HMAC-SHA256(session_secret, rest).
The manager scans it with their camera, which only works from about a metre away, so a valid scan
proves the two stood together. Both phones may be offline: the manager's phone keeps the scan time
and sends it later, and the window is judged against that scan time (±1 slot)."""
import hashlib
import hmac
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

WINDOW_SECONDS = 30
FAR_METERS = 50


@dataclass
class QrData:
    session_id: int
    visit_uuid: str
    pharmacy_id: int
    window: int


def qr_message(session_id: int, visit_uuid: str, pharmacy_id: int, window: int) -> str:
    return f"dv1|{session_id}|{visit_uuid}|{pharmacy_id}|{window}"


def qr_sign(secret: str, message: str) -> str:
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()[:16]


def parse_and_verify(payload: str, secret_for: Callable[[int], Optional[str]], scanned_at: datetime) -> QrData:
    parts = (payload or "").strip().split("|")
    if len(parts) != 6 or parts[0] != "dv1":
        raise ValueError("هذا الرمز ليس رمز زيارة مزدوجة")
    try:
        data = QrData(int(parts[1]), parts[2], int(parts[3]), int(parts[4]))
    except ValueError:
        raise ValueError("رمز الزيارة غير صالح")
    if not data.visit_uuid:
        raise ValueError("رمز الزيارة غير صالح")
    secret = secret_for(data.session_id)
    if not secret:
        raise ValueError("الجولة غير موجودة أو انتهت")
    expected = qr_sign(secret, "|".join(parts[:5]))
    if not hmac.compare_digest(expected, parts[5]):
        raise ValueError("رمز الزيارة غير صالح")
    if abs(int(scanned_at.timestamp()) // WINDOW_SECONDS - data.window) > 1:
        raise ValueError("انتهت صلاحية الرمز، امسح الرمز الظاهر الآن")
    return data


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def verification_flag(rep: tuple, mgr: tuple) -> str:
    """qr = both positions known and within FAR_METERS; far = farther; no_gps = a side has none."""
    if None in rep or None in mgr:
        return "no_gps"
    return "qr" if haversine_m(rep[0], rep[1], mgr[0], mgr[1]) <= FAR_METERS else "far"
