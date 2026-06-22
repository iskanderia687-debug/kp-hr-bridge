"""
KP-HR — ZKTeco K-50 Attendance Poller
รันบน PC Windows ที่อยู่ LAN เดียวกับเครื่องสแกน
"""

import time
import logging
from datetime import datetime, timezone
from zk import ZK
import firebase_admin
from firebase_admin import credentials, firestore

# ─────────────────────────────────────────────
# CONFIG — แก้ค่าตรงนี้อย่างเดียว
# ─────────────────────────────────────────────
ZK_IP       = "192.168.1.100"   # ← เปลี่ยนเป็น IP เครื่อง K-50
ZK_PORT     = 4370
ZK_PASSWORD = 0                 # default = 0 ถ้าไม่ได้ตั้ง password
ZK_TIMEOUT  = 10                # วินาที

POLL_INTERVAL = 300             # ดึงข้อมูลทุก 5 นาที (วินาที)
SERVICE_ACCOUNT = "kp-hr-serviceaccount.json"

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("poller.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# FIREBASE INIT
# ─────────────────────────────────────────────
cred = credentials.Certificate(SERVICE_ACCOUNT)
firebase_admin.initialize_app(cred)
db = firestore.client()
log.info("เชื่อมต่อ Firestore KP-HR สำเร็จ")

# ─────────────────────────────────────────────
# ดึงเวลา sync ล่าสุดจาก Firestore
# ─────────────────────────────────────────────
def get_last_sync_time():
    doc = db.collection("config").document("zk_sync").get()
    if doc.exists and "lastSyncAt" in doc.to_dict():
        return doc.to_dict()["lastSyncAt"]
    return None

def save_last_sync_time(ts):
    db.collection("config").document("zk_sync").set({
        "lastSyncAt": ts,
        "updatedAt": firestore.SERVER_TIMESTAMP
    }, merge=True)

# ─────────────────────────────────────────────
# บันทึก raw log ลง Firestore
# ─────────────────────────────────────────────
def save_raw_log(att):
    punch_time = att.timestamp
    if punch_time.tzinfo is None:
        punch_time = punch_time.replace(tzinfo=timezone.utc)

    doc_id = f"{att.user_id}_{punch_time.strftime('%Y%m%d%H%M%S')}"
    ref = db.collection("zk_raw_logs").document(doc_id)

    if ref.get().exists:
        return False  # ข้ามถ้ามีอยู่แล้ว

    ref.set({
        "zkUserId":   str(att.user_id),
        "punchTime":  punch_time,
        "punchType":  att.punch,       # 0=check-in, 1=check-out
        "status":     att.status,
        "processed":  False,
        "fetchedAt":  firestore.SERVER_TIMESTAMP
    })
    return True

# ─────────────────────────────────────────────
# Process raw log → attendance_log
# ─────────────────────────────────────────────
def process_raw_log(raw_ref, raw_data):
    zk_user_id = raw_data["zkUserId"]
    punch_time = raw_data["punchTime"]
    punch_type = raw_data["punchType"]

    # หาครูจาก zkUserId
    teachers = db.collection("teachers")\
                 .where("zkUserId", "==", zk_user_id)\
                 .where("status", "==", "active")\
                 .limit(1).get()

    if not teachers:
        log.warning(f"ไม่พบครูที่มี zkUserId={zk_user_id}")
        raw_ref.update({"processed": True, "processNote": "no_teacher_found"})
        return

    teacher = teachers[0]
    teacher_id = teacher.id
    teacher_data = teacher.to_dict()
    shift_id = teacher_data.get("shiftId")
    work_date = punch_time.date().isoformat()

    # ดึง shift
    shift_doc = db.collection("shifts").document(shift_id).get() if shift_id else None
    shift = shift_doc.to_dict() if shift_doc and shift_doc.exists else {}

    late_tolerance = shift.get("lateToleranceMin", 15)

    # หา attendance_log ของวันนี้
    log_id = f"{teacher_id}_{work_date}"
    log_ref = db.collection("attendance_logs").document(log_id)
    log_doc = log_ref.get()

    punch_hour_min = punch_time.strftime("%H:%M")

    if punch_type == 0 or not log_doc.exists:
        # CHECK-IN
        check_in_end = shift.get("checkInEnd", "08:30")
        is_late = punch_hour_min > check_in_end
        late_minutes = 0

        if is_late:
            check_in_end_dt = datetime.strptime(
                f"{work_date} {check_in_end}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=timezone.utc)
            late_minutes = max(0, int((punch_time - check_in_end_dt).total_seconds() / 60) - late_tolerance)

        data = {
            "teacherId":    teacher_id,
            "teacherName":  teacher_data.get("fullName", ""),
            "shiftId":      shift_id,
            "workDate":     work_date,
            "checkInTime":  punch_time,
            "checkOutTime": None,
            "workHours":    0,
            "isLate":       is_late,
            "lateMinutes":  late_minutes,
            "isAbsent":     False,
            "status":       "late" if is_late else "on_time",
            "source":       "zkteco",
            "syncedAt":     firestore.SERVER_TIMESTAMP
        }
        log_ref.set(data, merge=True)
        log.info(f"check-in: {teacher_data.get('fullName')} {punch_hour_min} {'[สาย]' if is_late else '[ตรงเวลา]'}")

    else:
        # CHECK-OUT — update เวลาออกและชั่วโมงทำงาน
        existing = log_doc.to_dict()
        check_in_time = existing.get("checkInTime")
        work_hours = 0

        if check_in_time:
            if check_in_time.tzinfo is None:
                check_in_time = check_in_time.replace(tzinfo=timezone.utc)
            delta = punch_time - check_in_time
            work_hours = round(delta.total_seconds() / 3600, 2)

        log_ref.update({
            "checkOutTime": punch_time,
            "workHours":    work_hours,
            "syncedAt":     firestore.SERVER_TIMESTAMP
        })
        log.info(f"check-out: {teacher_data.get('fullName')} {punch_hour_min} ({work_hours} ชม.)")

    raw_ref.update({"processed": True})

# ─────────────────────────────────────────────
# ดึงข้อมูลจากเครื่อง K-50
# ─────────────────────────────────────────────
def fetch_from_device():
    zk = ZK(ZK_IP, port=ZK_PORT, timeout=ZK_TIMEOUT, password=ZK_PASSWORD)
    conn = None
    try:
        log.info(f"กำลังเชื่อมต่อ K-50 ที่ {ZK_IP}:{ZK_PORT} ...")
        conn = zk.connect()
        conn.disable_device()

        last_sync = get_last_sync_time()
        attendances = conn.get_attendance()

        new_count = 0
        for att in attendances:
            punch_time = att.timestamp
            if punch_time.tzinfo is None:
                punch_time = punch_time.replace(tzinfo=timezone.utc)

            # ข้ามข้อมูลเก่ากว่า sync ล่าสุด
            if last_sync and punch_time <= last_sync:
                continue

            raw_ref = db.collection("zk_raw_logs").document(
                f"{att.user_id}_{punch_time.strftime('%Y%m%d%H%M%S')}"
            )
            saved = save_raw_log(att)
            if saved:
                process_raw_log(raw_ref, {
                    "zkUserId":  str(att.user_id),
                    "punchTime": punch_time,
                    "punchType": att.punch,
                    "status":    att.status
                })
                new_count += 1

        now_utc = datetime.now(timezone.utc)
        save_last_sync_time(now_utc)
        log.info(f"sync เสร็จ — พบ {new_count} รายการใหม่")

    except Exception as e:
        log.error(f"เชื่อมต่อ K-50 ไม่ได้: {e}")
    finally:
        if conn:
            conn.enable_device()
            conn.disconnect()

# ─────────────────────────────────────────────
# MAIN LOOP
# ─────────────────────────────────────────────
if __name__ == "__main__":
    log.info(f"KP-HR Poller เริ่มทำงาน — sync ทุก {POLL_INTERVAL // 60} นาที")
    while True:
        fetch_from_device()
        log.info(f"รอ {POLL_INTERVAL // 60} นาที ...")
        time.sleep(POLL_INTERVAL)
