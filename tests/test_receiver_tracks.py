"""The receiver's first-party path: does a contact's individual positions ride the
detection it uploads, and do they arrive in the shape the central server will accept?

Our own receivers used to upload one summary row per pass, so our flights came back
with an empty path while the DroneSight feed's flights had full tracks. radio_tracker
now buffers the fixes it hears for each live contact (key_to_positions) and attaches
them to every detection it enqueues. These tests cover the two things that can go
wrong: the buffer's own bookkeeping (thinning, the single-flight age bound, the cap,
and the MAC->UAS-ID re-key), and the end-to-end contract — that what reaches
enqueue_detection is a list of points the server's position validator would store
rather than reject.

The server contract is asserted here directly rather than imported: this is a
standalone receiver repo and does not vendor the central server. `uploadable()` below
is the contract the server's ingest_validation enforces, kept in sync with it by hand
— if that contract changes, this is one of the places that must change with it.

Run directly — no test framework required:

    python3 tests/test_receiver_tracks.py
"""
import math
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("CENTRAL_SERVER_URL", "http://127.0.0.1:9")

import radio_tracker as rt


# --- the server's position contract, restated locally (see module docstring) ---

_NUMERIC_FIELDS = ("altitude_m", "height_m", "speed_mps", "vertical_speed_mps",
                   "heading_deg")
_STRING_FIELDS = ("message_type", "height_ref")
_SENTINEL = "N/A"


def uploadable(point):
    """Return (ok, reason). Mirrors what the central server's validate_positions will
    accept for one point: a usable coordinate and a timestamp, numeric slots that are
    real numbers or JSON null (never the "N/A" sentinel or any other string), short
    string tags, an integer rssi, and no internal bookkeeping key leaking onto the
    wire."""
    if "_t" in point:
        return False, "internal _t was not stripped before upload"
    ts = point.get("observed_at")
    if not isinstance(ts, str) or not ts:
        return False, "observed_at missing"
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False, f"observed_at not parseable: {ts!r}"
    for coord, lo, hi in (("lat", -90, 90), ("lon", -180, 180)):
        v = point.get(coord)
        if not isinstance(v, float) or isinstance(v, bool) or not math.isfinite(v):
            return False, f"{coord} is not a finite number: {v!r}"
        if not lo <= v <= hi:
            return False, f"{coord} out of range: {v!r}"
    for field in _NUMERIC_FIELDS:
        v = point.get(field)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, float) or not math.isfinite(v):
            return False, f"{field} is not a float/null: {v!r}"
    rssi = point.get("rssi_dbm")
    if rssi is not None and (isinstance(rssi, bool) or not isinstance(rssi, int)):
        return False, f"rssi_dbm is not an int/null: {rssi!r}"
    for field in _STRING_FIELDS:
        v = point.get(field)
        if v is None:
            continue
        if not isinstance(v, str):
            return False, f"{field} is not a string/null: {v!r}"
        if len(v) > 32:
            return False, f"{field} longer than 32 chars"
    for key, v in point.items():
        if v == _SENTINEL:
            return False, f'{key} still carries the "N/A" sentinel'
    return True, ""


# --- harness ---

def isolate_tracks():
    """Clear contact state and point every side effect somewhere harmless, then record
    the positions handed to enqueue_detection so a test can read what would upload."""
    rt.LOG_FILE = os.path.join(tempfile.mkdtemp(), "detections.csv")
    rt.play_audio_alert = lambda *a, **k: None
    rt.remember_identity = lambda *a, **k: None
    rt.lookup_identity = lambda *a, **k: None
    for store in (rt.drone_state, rt.key_to_macs, rt.key_to_msg_count, rt.key_to_rssi,
                  rt.transport_mac_to_key, rt.pending_alert_timers,
                  rt.pending_alert_protocols, rt.sent_alert_tracker,
                  rt.key_to_first_seen, rt.key_to_last_seen, rt.key_to_position_at,
                  rt.key_to_positions):
        store.clear()
    rt.pipeline_counters["positions_uploaded"] = 0

    uploads = []

    def record(*args, **kwargs):
        uploads.append(kwargs.get("positions"))

    rt.enqueue_detection = record
    return uploads


def fix(lat, lon, **extra):
    base = {"lat": lat, "lon": lon, "uas_id": "RID-TRACK", "ua_type": "Helicopter"}
    base.update(extra)
    return base


def put(key, received_at, lat=32.0, lon=-96.0, **extra):
    """Append one fix to the buffer at a controlled capture time (what register_detection
    does per frame, but with an injected clock so thinning and the age bound are
    deterministic)."""
    decoded = fix(lat, lon, **extra)
    with rt.contact_lock:
        rt._record_position_locked(key, decoded, received_at, "BLE", -70)


def snapshot(key):
    return [{k: v for k, v in p.items() if k != "_t"} for p in rt.key_to_positions.get(key, ())]


def check(name, condition, detail=""):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return bool(condition)


# --- buffer bookkeeping (deterministic, injected clock) ---

def test_point_shape_passes_the_server_contract():
    print("a captured point is in the shape the server accepts")
    isolate_tracks()
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    # A fully-populated Location, plus a height whose reference is the "N/A" sentinel
    # and a vertical speed the decoder didn't provide — exactly the awkward cases.
    put("AA:BB:CC:DD:EE:FF", 1000.0, lat=32.98, lon=-96.75,
        altitude_m=210.4, height_m=58.0, height_ref="N/A", speed_mps=12.0,
        direction_deg=270.0)
    points = snapshot("AA:BB:CC:DD:EE:FF")
    ok = check("one point captured", len(points) == 1, f"{len(points)}")
    p = points[0] if points else {}
    good, reason = uploadable(p) if p else (False, "no point")
    ok &= check("it passes the upload contract", good, reason)
    ok &= check('the "N/A" height_ref became null', p.get("height_ref") is None,
                repr(p.get("height_ref")))
    ok &= check("a decoded number is a float", isinstance(p.get("altitude_m"), float),
                repr(p.get("altitude_m")))
    ok &= check("an absent number is null, not a string",
                p.get("vertical_speed_mps") is None, repr(p.get("vertical_speed_mps")))
    ok &= check("the message type is recorded", p.get("message_type") == "BLE",
                repr(p.get("message_type")))
    return ok


def test_a_non_numeric_coordinate_is_dropped():
    print("a frame with a junk coordinate records no point")
    isolate_tracks()
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    put("AA:BB:CC:DD:EE:FF", 1000.0, lat="not-a-number", lon=-96.0)
    return check("nothing was buffered", not rt.key_to_positions.get("AA:BB:CC:DD:EE:FF"),
                 str(rt.key_to_positions.get("AA:BB:CC:DD:EE:FF")))


def test_stream_is_thinned_to_about_one_per_second():
    print("positions faster than the min interval are thinned")
    isolate_tracks()
    rt.LOCAL_PATH_MIN_INTERVAL = 1.0
    rt.POSITION_BUFFER_SECONDS = 300.0
    key = "AA:BB:CC:DD:EE:FF"
    put(key, 1000.0)          # kept (buffer empty)
    put(key, 1000.3)          # dropped (0.3s < 1.0s)
    put(key, 1000.6)          # dropped
    put(key, 1001.2)          # kept (1.2s since last kept)
    put(key, 1001.5)          # dropped
    put(key, 1002.4)          # kept
    return check("only the spaced-out points are kept", len(snapshot(key)) == 3,
                 f"{len(snapshot(key))}")


def test_old_points_are_pruned_to_one_flight():
    print("points older than the flight window are pruned")
    isolate_tracks()
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    rt.POSITION_BUFFER_SECONDS = 300.0
    key = "AA:BB:CC:DD:EE:FF"
    for t in (0.0, 100.0, 200.0, 350.0, 500.0):
        put(key, t)
    points = rt.key_to_positions.get(key, [])
    newest = points[-1]["_t"] if points else 0
    oldest = points[0]["_t"] if points else 0
    ok = check("the buffer never spans more than the flight window",
               newest - oldest <= rt.POSITION_BUFFER_SECONDS,
               f"span {newest - oldest:.0f}s")
    ok &= check("the pre-window points are gone", oldest >= newest - rt.POSITION_BUFFER_SECONDS,
                f"oldest _t {oldest}")
    return ok


def test_buffer_is_capped():
    print("the buffer is capped at MAX_UPLOAD_POSITIONS")
    isolate_tracks()
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    rt.POSITION_BUFFER_SECONDS = 1e9       # take age out of it
    rt.MAX_UPLOAD_POSITIONS = 3
    key = "AA:BB:CC:DD:EE:FF"
    for i in range(6):
        put(key, 1000.0 + i, lat=32.0 + i * 0.001)
    points = rt.key_to_positions.get(key, [])
    ok = check("capped to the limit", len(points) == 3, f"{len(points)}")
    ok &= check("it kept the most recent points",
                [round(p["lat"], 3) for p in points] == [32.003, 32.004, 32.005],
                str([round(p["lat"], 3) for p in points]))
    rt.MAX_UPLOAD_POSITIONS = 1000
    rt.POSITION_BUFFER_SECONDS = 300.0
    return ok


def test_rekey_migrates_the_buffer():
    print("a MAC-keyed path moves to the UAS ID when it is learned")
    uploads = isolate_tracks()
    rt.PENDING_ALERT_GRACE_SECONDS = 0.3
    rt.ALERT_COOLDOWN = 120
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    mac = "AA:BB:CC:DD:EE:FF"
    # Two fixes heard as a bare MAC, then a frame that reveals the UAS ID.
    rt.register_detection(mac, {"lat": 32.0, "lon": -96.0}, "BLE", 1, -70)
    rt.register_detection(mac, {"lat": 32.01, "lon": -96.01}, "BLE", 1, -70)
    rt.register_detection(mac, {"uas_id": "RID-TRACK", "lat": 32.02, "lon": -96.02},
                          "BLE", 1, -70)
    time.sleep(0.7)
    ok = check("buffer is keyed by the UAS ID", "RID-TRACK" in rt.key_to_positions,
               str(list(rt.key_to_positions)))
    ok &= check("nothing left under the MAC", mac not in rt.key_to_positions,
                str(list(rt.key_to_positions)))
    pts = rt.key_to_positions.get("RID-TRACK", [])
    ok &= check("all three fixes carried over", len(pts) == 3, f"{len(pts)}")
    ordered = [p["_t"] for p in pts] == sorted(p["_t"] for p in pts)
    ok &= check("they are ordered by capture time", ordered,
                "" if ordered else "out of order")
    ok &= check("the detection uploaded the whole path",
                uploads and uploads[-1] and len(uploads[-1]) == 3,
                f"{uploads[-1] if uploads else None}")
    return ok


# --- end to end through register_detection / log_and_alert ---

def test_positions_ride_the_detection():
    print("a pass's positions are attached to the uploaded detection")
    uploads = isolate_tracks()
    rt.PENDING_ALERT_GRACE_SECONDS = 0.3
    rt.ALERT_COOLDOWN = 120
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    mac = "BB:BB:BB:BB:BB:BB"
    rt.register_detection(mac, fix(32.0, -96.0, altitude_m=200.0), "BLE", 1, -65)
    rt.register_detection(mac, fix(32.01, -96.01, altitude_m=205.0), "BLE", 1, -64)
    time.sleep(0.7)
    ok = check("the detection carried positions", uploads and uploads[0], str(uploads))
    pts = uploads[0] if uploads else []
    ok &= check("both fixes are present", len(pts) == 2, f"{len(pts)}")
    allgood = all(uploadable(p)[0] for p in pts)
    ok &= check("every uploaded point passes the contract", allgood,
                next((uploadable(p)[1] for p in pts if not uploadable(p)[0]), ""))
    ok &= check("the counter advanced", rt.pipeline_counters["positions_uploaded"] == 2,
                str(rt.pipeline_counters["positions_uploaded"]))
    return ok


def test_no_fix_frames_upload_no_positions():
    print("a contact that never had a fix uploads as a bare summary")
    uploads = isolate_tracks()
    rt.PENDING_ALERT_GRACE_SECONDS = 0.3
    rt.ALERT_COOLDOWN = 120
    mac = "CC:CC:CC:CC:CC:CC"
    rt.register_detection(mac, {"uas_id": "RID-NOGPS", "ua_type": "Helicopter"}, "BLE", 1, -70)
    rt.register_detection(mac, {"uas_id": "RID-NOGPS"}, "BLE", 1, -70)
    time.sleep(0.7)
    ok = check("the detection was still recorded", len(uploads) == 1, f"{len(uploads)}")
    ok &= check("it carried no positions", not uploads[0] if uploads else False,
                str(uploads[0] if uploads else None))
    ok &= check("the counter stayed at zero", rt.pipeline_counters["positions_uploaded"] == 0,
                str(rt.pipeline_counters["positions_uploaded"]))
    return ok


def test_points_accumulate_across_the_cooldown():
    print("mid-cooldown fixes reach the next detection (one continuous path)")
    uploads = isolate_tracks()
    rt.PENDING_ALERT_GRACE_SECONDS = 0.3
    rt.ALERT_COOLDOWN = 1
    rt.LOCAL_PATH_MIN_INTERVAL = 0.0
    rt.POSITION_BUFFER_SECONDS = 300.0
    mac = "DD:DD:DD:DD:DD:DD"

    # First detection (fires after the 0.3s grace, stamping the cooldown from ~then).
    rt.register_detection(mac, fix(32.0, -96.0), "BLE", 1, -70)
    time.sleep(0.6)
    # A fix heard while still inside the cooldown window — it must not be lost.
    rt.register_detection(mac, fix(32.01, -96.01), "BLE", 1, -70)
    time.sleep(1.2)   # now comfortably past the 1s cooldown
    # A fix that clears the cooldown and triggers the second detection.
    rt.register_detection(mac, fix(32.02, -96.02), "BLE", 1, -70)
    time.sleep(0.6)

    ok = check("two detections were uploaded", len(uploads) == 2, f"{len(uploads)}")
    first = uploads[0] if uploads else []
    second = uploads[1] if len(uploads) > 1 else []
    ok &= check("the first carried the opening fix", len(first) == 1, f"{len(first)}")
    ok &= check("the second carried the whole path so far (cumulative)",
                len(second) == 3, f"{len(second)}")
    lons = sorted(round(p["lon"], 2) for p in second)
    ok &= check("no mid-cooldown fix was dropped", lons == [-96.02, -96.01, -96.0][::-1] or
                lons == [-96.02, -96.01, -96.0], str(lons))
    return ok


TESTS = [
    test_point_shape_passes_the_server_contract,
    test_a_non_numeric_coordinate_is_dropped,
    test_stream_is_thinned_to_about_one_per_second,
    test_old_points_are_pruned_to_one_flight,
    test_buffer_is_capped,
    test_rekey_migrates_the_buffer,
    test_positions_ride_the_detection,
    test_no_fix_frames_upload_no_positions,
    test_points_accumulate_across_the_cooldown,
]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        wanted = {name.lstrip("-").replace("-", "_") for name in sys.argv[1:]}
        chosen = [t for t in TESTS if t.__name__ in wanted or
                  t.__name__.removeprefix("test_") in wanted]
        if not chosen:
            print(f"no test matches {sorted(wanted)}; known tests:")
            for t in TESTS:
                print(f"  {t.__name__.removeprefix('test_')}")
            sys.exit(2)
    else:
        chosen = TESTS

    results = [t() for t in chosen]
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)
