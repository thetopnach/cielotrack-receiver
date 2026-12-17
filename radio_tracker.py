import subprocess
import threading
import time
import csv
import json
import os
import re
import secrets
import sqlite3
import struct
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from dotenv import load_dotenv

import wifi_remote_id
from odid_decode import ODID_BLE_SERVICE_SIGNATURE, decode_message, extract_odid_message

load_dotenv()

# Merged per-drone Remote ID state. Both transports rotate/bundle message types
# (Basic ID, Location, System, ...), so fields accumulate here across captures.
drone_state = {}

# --- WHERE THIS RECEIVER'S OWN DATA LIVES ---
INSTALL_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE_DIR = "/var/lib/cielotrack"


def env_or(name, default):
    """An environment variable, where empty counts as unset.

    os.environ.get(name, default) does not do this, and the difference is not academic.
    .env files ship keys present and blank on purpose — `STATUS_FILE=` is in
    .env.example as a hint about what can be overridden — and load_dotenv puts that
    empty string into the environment, so the default never applies. The receiver then
    spends the day trying to write "" and ".tmp" into whatever its working directory
    happens to be.

    Found on the canary a minute after it first started, as
    `Could not write : PermissionError: [Errno 13] Permission denied: '.tmp'`. The
    status file is what update.sh reads to decide whether a release worked, so a
    receiver that cannot write one rolls back every release it is offered and records
    each as rejected.
    """
    value = os.environ.get(name, "").strip()
    return value or default


def state_directory():
    """The directory holding the queue, the credentials, the log and the status file.

    These used to sit beside the code, which works only for as long as the service is
    root and root owns the checkout. It cannot survive the service becoming an ordinary
    user: the updater runs as root and owns the install directory, so the service would
    be unable to *create* files there — and the writes that fail first are the ones that
    make new files, `outbox.db-wal` and `status.json.tmp`. That is not a prediction. It
    is the shape of the outage on 2026-08-15, where capture ran perfectly for seventeen
    hours while every detection failed to queue and every radio reported healthy.

    Resolution order, most explicit first:

      CIELOTRACK_STATE_DIR  named by hand, and by the tests
      STATE_DIRECTORY       set by systemd from StateDirectory=, which also creates the
                            directory and hands it to the service user
      /var/lib/cielotrack   its presence means an install that has been migrated, so a
                            tool run outside systemd reads the same files the service does
      the install directory an install that has not been migrated, behaving as before
    """
    for candidate in (os.environ.get("CIELOTRACK_STATE_DIR", ""),
                      # systemd passes a colon-separated list; ours is the first.
                      os.environ.get("STATE_DIRECTORY", "").split(":")[0]):
        # .strip() rather than truthiness alone: both of these arrive empty from a
        # stock .env, and an empty state directory would put every file at the
        # filesystem root. See env_or above.
        if candidate.strip():
            return candidate.strip()
    if os.path.isdir(DEFAULT_STATE_DIR):
        return DEFAULT_STATE_DIR
    return INSTALL_DIR


STATE_DIR = state_directory()

# --- MASTER CONFIGURATION ---
LOG_FILE = env_or("LOG_FILE", os.path.join(STATE_DIR, "amazon_drone_matches.csv"))

# --- 📡 HARDWARE INTERFACE ROUTING ---

# CAP_NET_RAW is bit 13 of the capability mask, CAP_NET_ADMIN bit 12 (linux/capability.h).
CAP_NET_RAW = 13


def effective_capabilities(status_path="/proc/self/status"):
    """This process's effective capability set as an integer, or 0 if it cannot be read.

    Zero is the safe answer to fall back on: it means "assume we hold nothing", which
    costs a sudo we may not have needed rather than skipping one we did. The path is an
    argument so this can be read against a known file rather than only against whatever
    the machine running the tests happens to grant.
    """
    try:
        with open(status_path) as handle:
            for line in handle:
                if line.startswith("CapEff:"):
                    return int(line.split()[1], 16)
    except (OSError, ValueError, IndexError):
        pass
    return 0


# Capabilities do not change under this process, so this is settled once, at import.
HAS_NET_RAW = bool(effective_capabilities() & (1 << CAP_NET_RAW)) or os.geteuid() == 0


def privileged(command):
    """A command list, with sudo prepended only when we do not already hold the
    capability these helpers need.

    The test is CAP_NET_RAW rather than "am I root", because those stopped being the
    same question when the service moved to its own user. Running with
    AmbientCapabilities=CAP_NET_RAW is not root and never will be, but it is exactly
    what hciconfig, hcitool and hcidump want — and prepending sudo there fails twice
    over: the user has no sudoers entry, and NoNewPrivileges blocks the setuid bit sudo
    needs anyway. That combination is what made every helper call fail silently when
    this was keyed on euid.

    euid 0 is still honoured for the case where /proc cannot be read at all, and someone
    running this by hand as an ordinary user still gets the sudo prompt they expect.
    """
    return list(command) if HAS_NET_RAW else ["sudo"] + list(command)


BLUETOOTH_SYSFS = "/sys/class/bluetooth"


def adapter_is_usb(name, sysfs=BLUETOOTH_SYSFS):
    """True if this adapter is a USB device rather than the board's own radio.

    Read from the device's subsystem link rather than the driver name, because driver
    names differ across chipsets and vendors while the subsystem does not.
    """
    try:
        subsystem = os.readlink(os.path.join(sysfs, name, "device", "subsystem"))
    except OSError:
        return False
    return os.path.basename(subsystem) == "usb"


def detect_ble_interface(sysfs=BLUETOOTH_SYSFS):
    """The Bluetooth adapter to capture on: BLE_INTERFACE if set, else the USB one.

    Not hardcoded to hci0, because the index is assigned at enumeration and a USB
    dongle that resets comes back as hci1 — at which point a hardcoded name makes the
    tracker exit on every start with the adapter sitting right there, working.

    Nor simply the lowest index, which is what this used to do. On a stock Raspberry Pi
    the onboard radio is enabled and takes an index too, so "lowest" is a coin flip
    decided by enumeration order: unplug the dongle for a moment and the receiver comes
    back listening on the onboard radio instead. That is not a theoretical risk. It
    happened on the first receiver ever provisioned by someone other than us, and it
    was invisible — extended scanning reported active, no fault was raised, and the
    only symptom was hearing almost nothing.

    So a USB adapter wins. That matches what the hardware requirements actually ask
    for: Bluetooth 5 extended advertising, which the boards' own radios frequently do
    not do well, and which is the whole reason a dongle is on the parts list. Set
    BLE_INTERFACE to override — a host deliberately using its onboard radio while a
    dongle is plugged in for something else is the one case this gets wrong.
    """
    override = os.environ.get("BLE_INTERFACE", "").strip()
    if override:
        return override
    try:
        found = sorted(n for n in os.listdir(sysfs) if n.startswith("hci"))
    except OSError:
        found = []
    if not found:
        print("⚠️ BLE: no Bluetooth adapter found; falling back to hci0")
        return "hci0"

    usb = [n for n in found if adapter_is_usb(n, sysfs)]
    if usb:
        if len(found) > 1:
            others = ", ".join(n for n in found if n != usb[0])
            print(f"📋 BLE: {len(found)} adapters present; using {usb[0]} (USB) "
                  f"rather than {others}. Set BLE_INTERFACE to override.")
        return usb[0]

    # No USB adapter at all: the board's own radio is what there is. Worth saying,
    # because it is usually a dongle that has fallen out rather than a design choice.
    print(f"⚠️ BLE: no USB adapter found; using {found[0]}, which is this board's own "
          f"radio. Bluetooth 5 extended advertising is often unsupported there, and a "
          f"receiver without it hears very little.")
    return found[0]


BLE_INTERFACE = detect_ble_interface()
# Alfa AWUS036ACM (MT7612U) in monitor mode. Separate radio from the BLE dongle, so the
# two capture paths never contend for airtime. Defaults to wlan1; set WIFI_INTERFACE to
# "none" to force the Wi-Fi path off. env_or (not os.environ.get) so a .env that ships the
# key present-but-blank still gets the default instead of silently disabling capture — the
# exact trap env_or exists for, and the reason a freshly-provisioned adapter once sat dark.
WIFI_INTERFACE = env_or("WIFI_INTERFACE", "wlan1")
if WIFI_INTERFACE.lower() in ("none", "off", "disabled"):
    WIFI_INTERFACE = ""

# Whether the Wi-Fi capture thread was actually started this session, reported in the
# heartbeat so "an interface is configured" is never mistaken for "we are capturing off
# it" — they diverge when the adapter is absent or NetworkManager has it as managed.
WIFI_CAPTURING = False

def parse_wifi_channels(raw):
    """Comma-separated channel list for the Wi-Fi radio to rotate across; a single
    value parks on it. Falls back to the NaN channels rather than failing to boot,
    since a typo here shouldn't take the whole tracker down."""
    channels = tuple(int(c) for c in raw.replace(",", " ").split() if c.strip().isdigit())
    if raw.strip() and not channels:
        print(f"⚠️ Wi-Fi: couldn't read WIFI_CHANNELS={raw!r}, using "
              f"{list(wifi_remote_id.CAPTURE_CHANNELS)}")
    return channels or wifi_remote_id.CAPTURE_CHANNELS

WIFI_CHANNELS = parse_wifi_channels(os.environ.get("WIFI_CHANNELS", ""))

def configured_position():
    """This unit's own coordinates from .env, reported in the heartbeat.

    Deliberately labelled as *configured* rather than as the device's location: it's
    whatever someone typed into .env, so a unit that was physically moved without
    that file being updated reports the old spot confidently. Kept separate from the
    address an operator enters centrally so the two can be compared — a disagreement
    between them is a real signal about a real unit, and averaging them into one
    "location" would destroy exactly that."""
    try:
        return {"lat": float(os.environ["BASE_LAT"]), "lon": float(os.environ["BASE_LON"]),
                "source": "configured"}
    except (KeyError, ValueError):
        return None

# --- RADIO STATE FOR HEARTBEATS ---
# What the radios are actually doing, for the fleet status view. Written by the
# capture paths as they set things up, and read by the heartbeat thread.
#
# Everything here is either measured at heartbeat time or recorded at the moment it
# happened — never a "healthy" flag the process sets once and forgets, which is
# precisely the thing that stays true while a radio quietly stops working.
radio_state = {
    "started_at": None,
    "ble_mode": None,          # "extended" | "legacy" | "failed"
    "ble_stream": None,        # the hcidump Popen handle, so liveness is the real thing
    "last_detection_at": {},   # protocol -> ISO timestamp
}

# --- COOLDOWN TRACKING VARIABLES ---
last_audio_time = 0
AUDIO_COOLDOWN = 10
sent_alert_tracker = {}
ALERT_COOLDOWN = 120

def play_audio_alert():
    """Generates an immediate localized audio chime alert."""
    subprocess.Popen(["speaker-test", "-t", "sine", "-f", "1200", "-l", "1"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

# --- CENTRAL SERVER REPORTING ---
# Every detection is queued locally (outbox.db) regardless of whether this device
# has been claimed yet or the central server is reachable — local capture (CSV,
# audio chime) never depends on the cloud side working. A background thread drains
# the outbox whenever it can.
CENTRAL_SERVER_URL = env_or("CENTRAL_SERVER_URL", "http://127.0.0.1:8090")
# Optional. A headless receiver buries its claim code in the journal; if the operator put
# an address here, the server can email the code so the box actually gets claimed. Purely
# for that reminder -- it never grants ownership (claiming still needs a signed-in
# session), the server sends at most one message per address ever, and every message
# carries an unsubscribe link.
CONTACT_EMAIL = env_or("CIELOTRACK_CONTACT_EMAIL", "").strip()
CREDENTIALS_FILE = env_or("CREDENTIALS_FILE",
                          os.path.join(STATE_DIR, "device_credentials.json"))
OUTBOX_DB = env_or("OUTBOX_DB", os.path.join(STATE_DIR, "outbox.db"))
SYNC_INTERVAL = 15
# An unclaimed receiver has nothing to upload and only polls to learn whether a human
# has claimed it. Checking every SYNC_INTERVAL means a board left unclaimed hits the
# server ~11k times a day forever, so back the claim-check off exponentially to this
# ceiling. It still registers immediately on boot and picks up its key within one
# interval of being claimed; only idle polling slows.
CLAIM_CHECK_MAX = 600
# Matches the server's expectation; it treats three missed intervals as offline.
HEARTBEAT_INTERVAL = 60


def installed_version(directory=None):
    """Which build this is, for the heartbeat.

    Read from git rather than a constant in the source, because a constant is exactly
    the thing that gets forgotten in the commit that matters. Falls back quietly: an
    install from a tarball with no .git is unusual but not broken, and a receiver must
    never fail to start over not knowing its own version number.

    When a final release and its release candidate land on the very same commit — a
    final cut without a code change since the rc — `git describe --tags` resolves the
    tie to the prerelease name, so a receiver running the final build reports itself as
    running an -rc and reads as stranded on a prerelease on the fleet page. So when
    several tags point at this exact commit, prefer a final release tag over a
    prerelease one. A prerelease is a tag with a hyphen after the version (-rc1, -rc2,
    -beta) — the same convention update.sh uses. A commit carrying only a prerelease
    tag — a genuine canary ahead of any release — still reports that prerelease; this
    only breaks ties, and it changes how the version is *reported*, never which release
    the updater installs.
    """
    directory = directory or os.path.dirname(os.path.abspath(__file__))

    def git(*args):
        # safe.directory because the service runs as root while the checkout is
        # usually owned by the operator, and git refuses to read a repository whose
        # owner differs. Naming the directory here rather than relying on ambient
        # config keeps this working under systemd, where HOME is not the root
        # account's own — and trusting it to report a version is not a new risk,
        # since this process is already executing the code inside it.
        return subprocess.run(
            ["git", "-c", f"safe.directory={directory}", "-C", directory, *args],
            capture_output=True, text=True, timeout=5)

    try:
        pointed = git("tag", "--points-at", "HEAD")
        if pointed.returncode == 0:
            finals = [tag for tag in pointed.stdout.split() if "-" not in tag]
            if finals:
                # versionsort.suffix is set for symmetry with update.sh: among finals
                # (none of which carry an -rc suffix) it changes nothing, but it keeps
                # the ordering identical to the one the updater uses to choose a release.
                ordered = git("-c", "versionsort.suffix=-rc", "tag",
                              "--sort=-v:refname", "--list", *finals)
                chosen = next((tag for tag in ordered.stdout.split() if tag), finals[0])
                # Preserve git describe's own --dirty signal: a modified tracked file on
                # an otherwise-tagged commit still reports <tag>-dirty. Untracked files
                # are left out, matching what `git describe --dirty` counts as dirty.
                dirty = git("status", "--porcelain", "--untracked-files=no")
                suffix = "-dirty" if dirty.returncode == 0 and dirty.stdout.strip() else ""
                return chosen + suffix

        # No final tag on this commit — only a prerelease (a canary ahead of any
        # release), or no tag at all. Keep the existing behaviour exactly: report the
        # prerelease name, or the bare short hash when the commit carries no tag.
        described = git("describe", "--tags", "--always", "--dirty")
        if described.returncode == 0 and described.stdout.strip():
            return described.stdout.strip()
    except Exception:
        pass
    return "unknown"


VERSION = installed_version()
HEARTBEAT_RETRY_INTERVAL = 10
HEARTBEAT_WARMUP_SECONDS = 20
# Matches the Wi-Fi path's retry cadence.
BLE_RETRY_SECONDS = 10
OUTBOX_BATCH_SIZE = 20
# How much of the top rejection reason rides along in the heartbeat. Enough to read the
# fault at a glance on the fleet page; the full text (already capped at 200 chars when
# stored) stays in outbox.db for anyone who shells in.
OUTBOX_REASON_MAX_CHARS = 120
# Several threads write this file: capture timers enqueue detections, the sync loop
# marks them sent, and identity writes land from finalisation. Without a busy timeout
# the loser of a race raises "database is locked" immediately and the caller loses
# whatever it was writing — for the enqueue path, that is a detection that was heard
# and then dropped.
SQLITE_BUSY_TIMEOUT = 10

_credentials = None
_credentials_lock = threading.Lock()


def stranded_credentials():
    """A device identity left behind in the install directory. Returns its path, or None.

    Only possible on an install whose state has moved but whose credential file did not
    come with it — an interrupted migration, or a hand-built unit that sets
    StateDirectory without moving anything.

    It is worth a check of its own because this is the one file whose loss is silent.
    Absent credentials are an ordinary state — a receiver that has never been claimed —
    so nothing below would report a problem: the receiver would generate a fresh device
    id, register as a stranger, and leave the operator with a dashboard pointing at a
    receiver that has stopped reporting and a new one nobody recognises. The old
    identity is still on disk the whole time.
    """
    if STATE_DIR == INSTALL_DIR:
        return None
    legacy = os.path.join(INSTALL_DIR, "device_credentials.json")
    if os.path.exists(CREDENTIALS_FILE) or not os.path.exists(legacy):
        return None
    return legacy


def refuse_if_credentials_stranded():
    """Stop rather than claim a new identity. Loud, reversible, and the data is intact."""
    legacy = stranded_credentials()
    if legacy is None:
        return
    print(f"✗ This receiver's identity is at {legacy}, but its state directory is "
          f"{STATE_DIR}.")
    print("  Starting now would register this receiver as a new device and orphan the "
          "one you claimed.")
    print(f"  Move it across first:  sudo ./migrate_state.py "
          f"--state-dir {STATE_DIR} --apply")
    raise SystemExit(1)


def refuse_if_credentials_unreadable(error):
    """Stop rather than re-register on an identity file we cannot read.

    The same stance as a stranded identity, for the same reason. A credentials file that
    exists but will not parse — truncated by a full disk, zeroed by a power cut before
    the atomic rename landed, or hand-edited — still stands for a device that may already
    be claimed. Regenerating would orphan it silently, and worse than the stranded case
    it would do so on every restart. So the file is left exactly where it is and the
    receiver stops loud, until the operator restores a good copy or removes it on purpose.
    The .tmp from an interrupted save, if one is sitting beside it, is the likeliest
    thing to hold the real identity."""
    salvage = CREDENTIALS_FILE + ".tmp"
    print(f"✗ This receiver's identity file at {CREDENTIALS_FILE} is unreadable: {error}.")
    print("  Starting now would register this receiver as a new device and orphan the "
          "one you claimed, so the file has been left untouched.")
    if os.path.exists(salvage):
        print(f"  An interrupted save may still hold it:  sudo mv {salvage} {CREDENTIALS_FILE}")
    print("  Restore a known-good backup, or — to deliberately start over as a new "
          "device — remove the file and restart.")
    raise SystemExit(1)


def get_credentials():
    """The one credential object every thread shares.

    Loading it separately per thread meant the API key written into the sync loop's
    copy when a receiver was claimed never reached the heartbeat thread's copy — so a
    freshly claimed receiver uploaded detections but never reported itself alive until
    the process restarted, and the fleet page showed it offline while it worked.
    ensure_claimed() mutates this dict in place, so sharing the object is the fix."""
    global _credentials
    with _credentials_lock:
        if _credentials is None:
            _credentials = load_or_create_credentials()
        return _credentials


def load_or_create_credentials():
    """A device's identity (device_id + bootstrap_secret) is generated once, locally,
    on first run — never issued by the server — and persisted so it survives restarts."""
    if os.path.exists(CREDENTIALS_FILE):
        try:
            with open(CREDENTIALS_FILE) as f:
                creds = json.load(f)
            # A file that parses to the wrong shape is as useless as one that does not
            # parse — an empty object, a list, or a dict missing the two fields that are
            # the identity — and loading it anyway would register this device as a
            # stranger with device_id None. Treat both the same.
            if not isinstance(creds, dict) or not creds.get("device_id") \
                    or not creds.get("bootstrap_secret"):
                raise ValueError("no device_id/bootstrap_secret in the file")
            return creds
        except (json.JSONDecodeError, ValueError, OSError) as error:
            refuse_if_credentials_unreadable(error)
    refuse_if_credentials_stranded()
    creds = {"device_id": str(uuid.uuid4()), "bootstrap_secret": secrets.token_urlsafe(32), "api_key": None}
    save_credentials(creds)
    return creds

def save_credentials(creds):
    """Writes the credential file readable only by its owner, atomically.

    It holds the API key that authorises this receiver to upload. Written with the
    process umask it could land world-readable, and a half-written file would leave a
    receiver unable to authenticate after a power cut.
    """
    temporary = CREDENTIALS_FILE + ".tmp"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w") as f:
        json.dump(creds, f, indent=2)
    os.replace(temporary, CREDENTIALS_FILE)
    try:
        os.chmod(CREDENTIALS_FILE, 0o600)   # also fixes a file created before this
    except OSError:
        pass

def init_outbox_db():
    conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
    # WAL lets the sync loop read while a capture thread writes, instead of the two
    # blocking each other. Set once here; it persists with the database file.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            sent_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mac_identity (
            mac TEXT PRIMARY KEY,
            uas_id TEXT NOT NULL,
            ua_type TEXT,
            id_type TEXT,
            last_decoded_at REAL NOT NULL
        )
    """)
    # Added after the fact: rows the server refused are kept with the reason rather
    # than retried forever or silently marked sent.
    if "error" not in {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}:
        conn.execute("ALTER TABLE outbox ADD COLUMN error TEXT")
    identity_columns = {r[1] for r in conn.execute("PRAGMA table_info(mac_identity)")}
    if "sightings" not in identity_columns:
        conn.execute("ALTER TABLE mac_identity ADD COLUMN sightings INTEGER NOT NULL DEFAULT 1")
    if "quarantined" not in identity_columns:
        conn.execute("ALTER TABLE mac_identity ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    conn.close()

# --- IDENTITY CACHE ---
# drone_state is pruned once a contact's cooldown expires, so each new sighting of the
# same aircraft starts from nothing. When a pass only yields a System message (operator
# location) we end up logging a bare MAC with every aircraft field N/A — even for a
# drone we've positively identified many times before. Remembering MAC -> identity
# across sightings recovers that.
#
# Anything recovered this way is marked inferred, never merged in as if freshly
# decoded: it's an inference from a hardware address, not something this pass actually
# heard, and an aviation log shouldn't blur that line. The TTL bounds the risk of a
# MAC being randomized or reassigned to a different aircraft.
# One sighting is a hint; several are a fact. A MAC seen once keeps its association
# for minutes, long enough to cover a single pass that arrives in fragments. Only a
# MAC decoded to the same UAS ID repeatedly, with no conflict, is trusted for days.
IDENTITY_WEAK_TTL_SECONDS = 15 * 60
IDENTITY_STRONG_TTL_SECONDS = 7 * 24 * 3600
IDENTITY_STRONG_SIGHTINGS = 3

def remember_identity(mac, telemetry):
    """Records a freshly *decoded* identity for this MAC. No-op for inferred values.

    Conflict-aware rather than latest-write-wins. A MAC that has reported two different
    UAS IDs is not evidence of anything: it is either randomised, reassigned, or being
    spoofed, and the previous behaviour — overwrite and keep serving inferences for a
    week — turned that into confidently mislabelled aircraft. Such a MAC is quarantined
    instead, and never used for inference again until it is decoded consistently.
    """
    uas_id = telemetry.get("uas_id")
    if not uas_id or uas_id == "N/A":
        return
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        existing = conn.execute("SELECT * FROM mac_identity WHERE mac = ?", (mac,)).fetchone()
        now = time.time()
        if existing is None:
            conn.execute(
                "INSERT INTO mac_identity (mac, uas_id, ua_type, id_type, last_decoded_at, "
                "sightings, quarantined) VALUES (?, ?, ?, ?, ?, 1, 0)",
                (mac, uas_id, telemetry.get("ua_type"), telemetry.get("id_type"), now))
        elif existing["uas_id"] == uas_id:
            # Same answer again. Each independent sighting is what earns this
            # association the right to be inferred from later.
            conn.execute(
                "UPDATE mac_identity SET ua_type=?, id_type=?, last_decoded_at=?, "
                "sightings=sightings+1 WHERE mac=?",
                (telemetry.get("ua_type"), telemetry.get("id_type"), now, mac))
        else:
            conn.execute(
                "UPDATE mac_identity SET quarantined=1, last_decoded_at=? WHERE mac=?",
                (now, mac))
            print(f"⚠️ Identity conflict for {mac}: had {existing['uas_id']}, now {uas_id} — "
                  f"quarantined, no longer used for inference")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"⚠️ Identity cache write failed for {mac}: {e}")

def lookup_identity(macs):
    """A previously decoded identity for any of these MACs, or None.

    Two horizons rather than one. A single sighting is weak evidence and expires in
    minutes; an association seen repeatedly, with no conflicting ID, is trusted for
    days. That keeps the thing the cache was built for — naming an aircraft whose pass
    only yielded a System message — without letting one stray decode label a different
    airframe for a week.
    """
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        placeholders = ','.join('?' * len(macs))
        rows = conn.execute(
            f"SELECT * FROM mac_identity WHERE mac IN ({placeholders}) AND quarantined = 0 "
            f"ORDER BY last_decoded_at DESC", list(macs)).fetchall()
        conn.close()
        now = time.time()
        for row in rows:
            age = now - row["last_decoded_at"]
            horizon = (IDENTITY_STRONG_TTL_SECONDS
                       if (row["sightings"] or 0) >= IDENTITY_STRONG_SIGHTINGS
                       else IDENTITY_WEAK_TTL_SECONDS)
            if age <= horizon:
                return dict(row)
        return None
    except Exception as e:
        print(f"⚠️ Identity cache read failed: {e}")
        return None

def _csv_value(value):
    """Show an absent number as "N/A" in the local CSV a person reads.

    The decoder reports an absent numeric field as None, which travels to the central
    server as JSON null (a number the server accepts, where the string "N/A" was
    rejected and discarded the whole detection). The local CSV is read by a person,
    though, so None becomes "N/A" here — at the CSV layer only, never in the uploaded
    payload. The two paths are deliberately separate: null on the wire, "N/A" on the
    page."""
    return "N/A" if value is None else value


def _number_or_none(value):
    """Coerce a decoded numeric field to a float, or None if absent/unparseable.

    A position point travels to the server as numbers or JSON null, never the "N/A"
    sentinel the local CSV uses: the server rejects a string in a numeric slot and
    would drop the whole detection (the same N/A-sentinel loss that bit the summary
    fields). Mirrors _csv_value's other half — null on the wire, "N/A" on the page."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _present(value):
    """A string field for a position point, or None when absent.

    Drops the "N/A" sentinel so a missing height-reference travels as null rather than
    the literal string, which the server would otherwise store and serve verbatim."""
    if value is None or value == "N/A":
        return None
    return value


def enqueue_detection(icao_hex, protocol, telemetry, detected_at, identity_source="decoded",
                      message_count=0, rssi_dbm=None, positions=None):
    payload = {
        "detected_at": detected_at,
        "mac": icao_hex,
        "protocol": protocol,
        "uas_id": telemetry.get("uas_id"),
        "ua_type": telemetry.get("ua_type"),
        "lat": telemetry.get("lat"),
        "lon": telemetry.get("lon"),
        "altitude_m": telemetry.get("altitude_m"),
        "speed_mps": telemetry.get("speed_mps"),
        "operator_lat": telemetry.get("operator_lat"),
        "operator_lon": telemetry.get("operator_lon"),
        "operator_altitude_m": telemetry.get("operator_altitude_m"),
        "identity_source": identity_source,
        "message_count": message_count,
        "altitude_ref": telemetry.get("altitude_ref", "N/A"),
        "height_m": telemetry.get("height_m"),
        "height_ref": telemetry.get("height_ref", "N/A"),
        "operator_location_type": telemetry.get("operator_location_type", "N/A"),
        "rssi_dbm": rssi_dbm,
    }
    # The flight's individual positions, when this receiver recorded a path for it.
    # Omitted entirely for a contact with none, so an unchanged summary-only upload is
    # byte-for-byte what it was before — the server treats a detection without this
    # field exactly as it always has. Attached as the whole buffer every time rather
    # than a delta, so the server's INSERT OR REPLACE on (flight, observed_at, receiver)
    # reassembles a continuous pass idempotently across the several detections one pass
    # produces (one per cooldown window), losing nothing in the gaps.
    if positions:
        payload["positions"] = positions
    # The one write that must never fail silently: this is the only copy of a
    # detection that has not reached the server yet. It used to be uncaught, so a lock
    # contention here raised inside a timer thread, where nothing was watching, and the
    # detection was simply gone.
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        conn.execute("INSERT INTO outbox (payload_json, created_at) VALUES (?, ?)",
                     (json.dumps(payload), detected_at))
        conn.commit()
        conn.close()
        with contact_lock:
            queue_health["failing_since"] = None
    except Exception as e:
        with contact_lock:
            pipeline_counters["enqueue_failures"] += 1
            if queue_health["failing_since"] is None:
                queue_health["failing_since"] = detected_at
        print(f"⚠️ Could not queue detection for upload ({type(e).__name__}: {e}) — "
              f"it is still in the local CSV")

def _central_request(method, path, headers=None, body=None, timeout=10):
    url = f"{CENTRAL_SERVER_URL}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                  headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode())

def ensure_claimed(creds):
    """Registers the device (idempotent) and, if a human has since claimed it via
    the claim code, picks up the real API key. Never blocks/retries in a loop here —
    called once per sync cycle so a slow/unreachable server can't stall local capture."""
    if creds.get("api_key"):
        return True
    try:
        body = {"device_id": creds["device_id"], "bootstrap_secret": creds["bootstrap_secret"]}
        # Only when the operator opted in by setting it. The server treats this as a
        # reminder address, not a binding -- claiming still needs a signed-in session --
        # so it cannot be used to hijack a device the way an email-plus-code claim once
        # could. Omitted entirely when unset, so a receiver that gave no address is never
        # mailed. See CONTACT_EMAIL above.
        if CONTACT_EMAIL:
            body["contact_email"] = CONTACT_EMAIL
        _central_request("POST", "/v1/devices/claim", body=body)
        status = _central_request("GET", f"/v1/devices/{creds['device_id']}/status",
                                   headers={"X-Bootstrap-Secret": creds["bootstrap_secret"]})
        if status.get("status") == "claimed" and status.get("api_key"):
            creds["api_key"] = status["api_key"]
            save_credentials(creds)
            print(f"✅ Central server: device claimed, now reporting detections.")
            return True
        if status.get("claim_code"):
            # Points at the page, not the API, on purpose: claiming needs a signed-in
            # session. The optional CONTACT_EMAIL sent at registration is only a reminder
            # address the server may mail this code to -- never a claim credential, so it
            # cannot bind the device to an address the way an email-plus-code claim once
            # could. This message is the fallback for a receiver that gave no address.
            print(f"🔑 Central server: unclaimed. Claim code: {status['claim_code']} "
                  f"— enter this at {CENTRAL_SERVER_URL}/receivers")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"⚠️ Central server unreachable during claim check: {e}")
    return False

def sync_outbox(creds):
    conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, payload_json FROM outbox WHERE sent_at IS NULL AND error IS NULL "
        "ORDER BY id LIMIT ?",
        (OUTBOX_BATCH_SIZE,)
    ).fetchall()
    if not rows:
        conn.close()
        return

    detections = [json.loads(r["payload_json"]) for r in rows]
    ids = [r["id"] for r in rows]
    try:
        try:
            result = _central_request("POST", "/v1/detections/batch",
                                      headers={"Authorization": f"Bearer {creds['api_key']}"},
                                      body={"detections": detections})
        except urllib.error.HTTPError as e:
            # A batch where every row was rejected answers 400 with the same body shape
            # as a partial success. Reading it is what separates "the server refused
            # these rows" from "the network is down" — the first must not be retried
            # forever, the second must be.
            if e.code != 400:
                raise
            try:
                result = json.loads(e.read().decode())
            except Exception:
                raise e

        # The server accepts good rows and reports the bad ones by index. Marking the
        # whole batch sent on any 2xx quietly discarded exactly the rows that needed
        # attention, and left no trace that anything had been refused.
        rejected = {}
        for entry in (result or {}).get("errors") or []:
            index = entry.get("index")
            if isinstance(index, int) and 0 <= index < len(ids):
                rejected[ids[index]] = str(entry.get("error", "rejected"))[:200]

        accepted = [i for i in ids if i not in rejected]
        now = datetime.now(timezone.utc).isoformat()
        if accepted:
            conn.execute(
                f"UPDATE outbox SET sent_at = ? WHERE id IN ({','.join('?' * len(accepted))})",
                [now] + accepted)
        for row_id, reason in rejected.items():
            # Kept, not deleted, and excluded from future batches: validation failures
            # are deterministic, so retrying them forever would block the queue behind
            # rows that can never succeed.
            conn.execute("UPDATE outbox SET error = ? WHERE id = ?", (reason, row_id))
        conn.commit()

        truncated = (result or {}).get("errors_truncated") or 0
        if accepted:
            print(f"📡 Central server: synced {len(accepted)} detection(s).")
        if rejected or truncated:
            sample = next(iter(rejected.values()), "")
            print(f"⚠️ Central server rejected {len(rejected) + truncated} detection(s), "
                  f"kept locally for inspection: {sample}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"⚠️ Central server sync failed, will retry: {e}")
    finally:
        conn.close()

def outbox_unwritable():
    """Why this process cannot write its upload queue, or None if it can.

    Asked every heartbeat rather than waiting for a detection to fail, because a receiver
    over a quiet sky may not try to queue anything for days, and the fault is fixed by
    the hour the operator hears about it, not the hour a drone happens to fly over. The
    files are checked first, because the usual cause is SQLite's side files left owned by
    root and the message should name the file; then a write lock is taken and released,
    which is what an insert needs and what a read-only file refuses. A lock that is merely
    busy is not a fault: the sync thread holds it every few seconds."""
    directory = os.path.dirname(OUTBOX_DB) or "."
    if not os.access(directory, os.W_OK | os.X_OK):
        return f"cannot write to {directory}"
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = OUTBOX_DB + suffix
        if os.path.exists(path) and not os.access(path, os.W_OK):
            return f"{os.path.basename(path)} is not writable by this user"
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            return None
        return f"{type(e).__name__}: {e}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def collect_radio_status():
    """Measured radio state for the heartbeat.

    Reads the hardware rather than internal beliefs wherever it can: monitor mode and
    channel come from `iw`, not from what was requested at boot, because the failure
    that matters is NetworkManager reclaiming the interface hours later while every
    internal flag still says it was configured correctly.

    `problems` is the part the fleet view acts on. A device that is reachable but has
    a dead radio would otherwise show as healthy, since it is still heartbeating."""
    problems = []

    ble_stream = radio_state["ble_stream"]
    ble_alive = ble_stream is not None and ble_stream.poll() is None
    if not ble_alive:
        problems.append("ble_stream_down")
    if radio_state["ble_mode"] == "legacy":
        # Not fatal, but it silently drops Bluetooth 5 Long Range coverage, and it
        # happens on any restart where the controller was left scanning.
        problems.append("ble_legacy_scanning")
    elif radio_state["ble_mode"] != "extended":
        problems.append("ble_not_scanning")

    wifi = {"interface": WIFI_INTERFACE or None, "mode": None, "channel": None,
            "capturing": WIFI_CAPTURING}
    if WIFI_INTERFACE:
        try:
            out = subprocess.run(["iw", "dev", WIFI_INTERFACE, "info"],
                                 capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("type "):
                    wifi["mode"] = line.split(None, 1)[1]
                elif line.startswith("channel "):
                    wifi["channel"] = int(line.split()[1])
        except Exception as e:
            wifi["error"] = str(e)
        # `iw` is not installed everywhere; read monitor state from sysfs as a fallback so
        # the mode is still measured (ARPHRD 803 == monitor) rather than left unknown.
        if wifi["mode"] is None:
            try:
                with open(f"/sys/class/net/{WIFI_INTERFACE}/type") as fh:
                    wifi["mode"] = "monitor" if fh.read().strip() == "803" else "managed"
            except OSError:
                pass
        # The failure that used to read as healthy: an interface is named and even sits in
        # monitor mode, but the receiver never opened a capture thread on it (adapter absent
        # at boot, or a blank WIFI_INTERFACE that disabled the path). Report it distinctly
        # from NetworkManager reclaiming a live capture (wifi_not_monitor).
        if not WIFI_CAPTURING:
            problems.append("wifi_configured_not_capturing")
        elif wifi["mode"] != "monitor":
            problems.append("wifi_not_monitor")

    # Before anything else opens the queue: closing a connection lets SQLite tidy away a
    # stray side file it can delete, which would hide the very fault this looks for.
    queue_error = outbox_unwritable()

    # Split what is genuinely waiting to upload from what the server has already
    # refused. A rejected row keeps sent_at NULL forever — it is kept, not deleted, and
    # excluded from every future batch (sync_outbox selects WHERE error IS NULL) — so a
    # plain `sent_at IS NULL` count folds dead rows into the live queue and never drains.
    # That is exactly how the height_m="N/A" bug read on the fleet page: a receiver
    # "stuck" at 80-odd queued that was in fact uploading fine and simply holding that
    # many permanently-refused rows. `outbox_rejected` names them as a data-quality fault
    # rather than a backlog, and the top reason travels with the heartbeat so an operator
    # sees *why* without shelling into the Pi.
    pending = rejected = rejected_reason = None
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        pending, rejected = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE sent_at IS NULL AND error IS NULL), "
            "       COUNT(*) FILTER (WHERE sent_at IS NULL AND error IS NOT NULL) "
            "FROM outbox").fetchone()
        if rejected:
            # Cheap: a GROUP BY over the handful of refused rows, only when there are
            # any. Truncated because the reason is for a glance on the fleet page, not
            # the full stored text (which sync_outbox already caps at 200 chars).
            top = conn.execute(
                "SELECT error FROM outbox WHERE sent_at IS NULL AND error IS NOT NULL "
                "GROUP BY error ORDER BY COUNT(*) DESC, error LIMIT 1").fetchone()
            if top and top[0]:
                rejected_reason = top[0][:OUTBOX_REASON_MAX_CHARS]
        conn.close()
    except Exception:
        pending = rejected = rejected_reason = None

    # Writes that failed since the last heartbeat. These are the faults a healthy-looking
    # receiver hides: capture, decoding and the heartbeat itself all keep working while
    # every detection fails to reach the queue, so nothing else here goes red. `problems`
    # stays empty, the radios really are fine, and outbox_pending reads 0 precisely
    # *because* nothing could be enqueued — three green signals for a receiver uploading
    # nothing. A counter that only moves when a write actually fails has no such blind
    # spot, and cannot be confused with a quiet sky.
    #
    # The queue fault is held, not blinked. It used to be raised only in the heartbeat
    # right after a new failure, so a receiver that could not queue anything for two
    # months (2026-10-13 to 12-14) raised it for one minute each time a drone flew over and
    # read healthy the rest of the time. It now stays up from the first failed insert until
    # an insert succeeds; a single lock contention still clears on the very next
    # detection, so it cannot latch on a fault that has gone. The probe covers the quiet
    # sky, where nothing is tried and nothing fails.
    with contact_lock:
        failures = {name: pipeline_counters[name] for name in reported_failures}
        failing_since = queue_health["failing_since"]
    if failing_since is not None or failures["enqueue_failures"] > reported_failures["enqueue_failures"]:
        problems.append("detections_not_queued")
    if queue_error:
        problems.append("outbox_unwritable")
    if failures["status_write_failures"] > reported_failures["status_write_failures"]:
        problems.append("status_file_unwritable")
    reported_failures.update(failures)

    return {
        "started_at": radio_state["started_at"],
        "version": VERSION,
        "rejected_releases": rejected_releases(),
        "ble": {"mode": radio_state["ble_mode"], "stream_alive": ble_alive},
        "wifi": wifi,
        "last_detection_at": dict(radio_state["last_detection_at"]),
        "outbox_pending": pending,
        "outbox_rejected": rejected,
        "outbox_rejected_reason": rejected_reason,
        "enqueue_failures": failures["enqueue_failures"],
        "queue_failing_since": failing_since,
        "queue_error": queue_error,
        "status_write_failures": failures["status_write_failures"],
        "position": configured_position(),
        "problems": problems,
    }



# A local answer to "is this receiver working", written every heartbeat.
#
# Health was previously visible only through the cloud, so diagnosing a receiver meant
# the server had to be reachable and the receiver had to be claimed — precisely the
# things that are often broken when someone is diagnosing a receiver. This file needs
# neither.
STATUS_FILE = env_or("STATUS_FILE", os.path.join(STATE_DIR, "status.json"))

# Written by update.sh when a release failed its check here and was rolled back. The
# receiver is healthy afterwards — it is running the last version that worked — so this
# is deliberately not a fault. It is news about the *release*, and it is only useful
# centrally: one receiver refusing a version is a local curiosity, and thirty refusing
# the same version is the only warning anyone gets that a release should be withdrawn.
REJECTED_FILE = env_or("REJECTED_FILE", "/etc/cielotrack/rejected")


def rejected_releases():
    """Versions this receiver installed, found broken, and rolled back from."""
    versions = []
    try:
        with open(REJECTED_FILE) as handle:
            for line in handle:
                line = line.split("#", 1)[0].strip()
                if line:
                    versions.append(line)
    except OSError:
        # No file is the ordinary case: nothing has ever failed here.
        return []
    return versions
SESSION_ID = secrets.token_hex(4)


def write_status_file(radio_status):
    """Writes the current status atomically, or logs why it could not.

    Atomic because a reader is usually a person or script checking during a fault, and
    half a JSON document is worse than a stale one.
    """
    with contact_lock:
        counters = json.loads(json.dumps(pipeline_counters))
    # last_frame_at is kept as an epoch float on the hot path and rendered here, so the
    # published shape is unchanged for anything reading status.json.
    counters["last_frame_at"] = {
        protocol: datetime.fromtimestamp(seen, timezone.utc)
                          .strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
        for protocol, seen in counters.get("last_frame_at", {}).items()
    }
    payload = {
        "session": SESSION_ID,
        "started_at": radio_state["started_at"],
        "written_at": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
        "radios": radio_status,
        "pipeline": counters,
        "outbox": outbox_summary(),
    }
    try:
        temporary = STATUS_FILE + ".tmp"
        with open(temporary, "w") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(temporary, STATUS_FILE)
    except Exception as e:
        with contact_lock:
            pipeline_counters["status_write_failures"] += 1
        print(f"⚠️ Could not write {STATUS_FILE}: {type(e).__name__}: {e}")


def outbox_summary():
    """How much is waiting, sent, and refused — the queue's own health."""
    try:
        conn = sqlite3.connect(OUTBOX_DB, timeout=SQLITE_BUSY_TIMEOUT)
        row = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE sent_at IS NULL AND error IS NULL), "
            "       COUNT(*) FILTER (WHERE sent_at IS NOT NULL), "
            "       COUNT(*) FILTER (WHERE error IS NOT NULL) FROM outbox").fetchone()
        conn.close()
        return {"pending": row[0], "sent": row[1], "rejected": row[2]}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def heartbeat_loop(creds):
    """Reports liveness plus measured radio state on a fixed interval.

    Separate from the detection sync on purpose: detections are event-driven and a
    quiet sky produces none for hours, so they can't distinguish a working receiver
    over an empty neighbourhood from a dead one. A heartbeat is the only signal that
    keeps arriving when nothing is flying."""
    # Let the radios finish coming up before reporting on them. Bringing up the BLE
    # adapter, negotiating extended scanning and starting the capture pipe takes a
    # few seconds, so an immediate first report describes a half-booted device and
    # flags problems that resolve themselves — the fastest way to teach an operator
    # to ignore this page. Well inside the offline threshold, so a device that dies
    # during boot still shows up as never reporting.
    time.sleep(HEARTBEAT_WARMUP_SECONDS)
    while True:
        delay = HEARTBEAT_INTERVAL
        # Written first and unconditionally: local health must not depend on the
        # receiver being claimed or the server being reachable, which are exactly the
        # conditions under which someone goes looking for it.
        radio_status = collect_radio_status()
        write_status_file(radio_status)
        try:
            if creds.get("api_key"):
                _central_request(
                    "POST", f"/v1/devices/{creds['device_id']}/heartbeat",
                    headers={"Authorization": f"Bearer {creds['api_key']}"},
                    body={"status": radio_status})
        except Exception as e:
            # Never fatal and never noisy: the central server being unreachable must
            # not disturb local capture, which is the part that actually matters.
            # Retry sooner than the normal cadence, because the common cause is both
            # services restarting together and this one winning the race — otherwise a
            # device looks offline for a full interval over a one-second overlap.
            delay = HEARTBEAT_RETRY_INTERVAL
            print(f"⚠️ Heartbeat failed (retrying in {delay}s): {e}")
        time.sleep(delay)


def central_sync_loop():
    """Runs in a background thread for the life of the process — local BLE capture
    in the main thread never waits on any of this."""
    init_outbox_db()
    creds = get_credentials()
    # Backoff applies only to the unclaimed claim-check. A claimed receiver takes the
    # api_key branch and uploads on the normal cadence, never touching this.
    claim_backoff = SYNC_INTERVAL
    next_claim_at = 0.0
    while True:
        try:
            if creds.get("api_key"):
                sync_outbox(creds)
            elif time.monotonic() >= next_claim_at:
                if ensure_claimed(creds):
                    sync_outbox(creds)
                    claim_backoff = SYNC_INTERVAL
                else:
                    claim_backoff = min(claim_backoff * 2, CLAIM_CHECK_MAX)
                next_claim_at = time.monotonic() + claim_backoff
        except Exception as e:
            print(f"⚠️ Central sync loop error: {e}")
        time.sleep(SYNC_INTERVAL)

# HCI LE Meta subevents carrying advertisements. Both are handled because the two
# report formats differ:
#
#   04 3E <len> 02 <n> <report>...              legacy
#   04 3E <len> 0D <n> <report>...              extended
#
# Extended reports are what a Bluetooth 5 controller emits once extended scanning is
# enabled — including for legacy advertisers — so rejecting them (as this did
# originally) silently discards *everything* in that mode, and blinds the receiver to
# Bluetooth 5 Long Range Remote ID entirely.
#
# <n> is num_reports: a single event routinely batches several advertisers' reports,
# each with its own address and its own advertising data. Per report:
#
#   0x02 legacy:   event_type(1) addr_type(1) address(6)
#                  | data_length(1) | data | rssi(1)
#   0x0D extended: event_type(2) addr_type(1) address(6) primary_phy(1)
#                  secondary_phy(1) sid(1) tx_power(1) rssi(1)
#                  periodic_adv_interval(2) direct_addr_type(1) direct_addr(6)
#                  | data_length(1) | data
#
# Reports are variable-length, so report N is only reachable by walking reports
# 0..N-1 — the fixed offset this used to index by always returned the *first*
# report's address, which attributed a later report's Remote ID payload to an
# unrelated device's MAC. Sizes below are (address offset within the report, bytes
# before data_length, bytes after data, RSSI offset).
#
# The two formats put RSSI in different places: extended carries it in the header at
# a fixed offset, legacy carries it in the trailer byte after the variable-length
# data, so its position is only known once that report's length has been read. None
# means "the trailer byte".
ADV_REPORT_LAYOUTS = {0x02: (2, 8, 1, None), 0x0D: (3, 23, 0, 13)}

# Spec value for "RSSI not available" — a real reading is negative, so letting 127
# through would look like an impossibly strong signal.
RSSI_UNAVAILABLE = 127

def hcidump_event_bytes(packet_str):
    """hcidump -R prints one HCI event as '> ' followed by hex byte tokens, wrapped
    across indented continuation lines. Stops at the first token that isn't a hex
    byte, since anything past it would shift every offset that follows."""
    raw = bytearray()
    for token in packet_str.replace('>', '').split():
        if not re.fullmatch(r'[0-9A-Fa-f]{2}', token):
            break
        raw.append(int(token, 16))
    return bytes(raw)

def parse_adv_reports(event):
    """Walks an HCI LE Advertising Report event and returns [(address, adv_data,
    rssi_dbm)] for every report it carries, each address and signal level paired with
    the data from that same report. rssi_dbm is None when the controller reported it
    as unavailable. Empty for anything that isn't a legacy (0x02) or extended (0x0D)
    report event."""
    if len(event) < 5 or event[0] != 0x04 or event[1] != 0x3E:
        return []
    layout = ADV_REPORT_LAYOUTS.get(event[3])
    if layout is None:
        return []
    addr_offset, header_len, trailer_len, rssi_offset = layout
    # event[2] is the HCI parameter length; ignore anything the dump ran on past it.
    event = event[:3 + event[2]]

    reports = []
    pos = 5
    for _ in range(event[4]):
        if pos + header_len >= len(event):
            break
        data_start = pos + header_len + 1
        data_end = data_start + event[pos + header_len]
        addr = event[pos + addr_offset:pos + addr_offset + 6]
        # Header-relative for extended, the trailer byte after this report's data for
        # legacy — which is only locatable now that data_end is known.
        rssi_at = pos + rssi_offset if rssi_offset is not None else data_end
        rssi = None
        if rssi_at < len(event):
            raw = struct.unpack('b', event[rssi_at:rssi_at + 1])[0]
            rssi = None if raw == RSSI_UNAVAILABLE else raw
        reports.append((
            ':'.join(f'{b:02X}' for b in reversed(addr)) if len(addr) == 6 else None,
            event[data_start:data_end],
            rssi,
        ))
        if data_end + trailer_len > len(event):
            # Event truncated mid-report: what we just took is all there is of it,
            # and where the next report would start is no longer knowable.
            break
        pos = data_end + trailer_len
    return reports

# ASTM F3411 broadcasts rotate through several message types (Basic ID, Location,
# System, Self ID, ...) roughly once every 1-3s each. Logging the instant the FIRST
# one decodes means the CSV row only ever reflects whichever type happened to show
# up first — checked across a real capture session, only 2 of 18 logged hits ever
# had both a UAS ID and a position. Instead, wait a short grace period after the
# first decoded field to let more message types roll in and enrich the same
# drone_state entry before actually writing/alerting.
PENDING_ALERT_GRACE_SECONDS = 10
pending_alert_timers = {}
pending_alert_protocols = {}
# One lock for the whole contact lifecycle, not just the timer dictionaries.
#
# Capture runs on two threads (BLE and Wi-Fi) and finalisation runs on a third, and
# they all mutate the same maps. Only the timer dicts were guarded, so a re-key could
# interleave with a finalisation or with the other transport's merge — several
# dictionary operations that must happen together, on data another thread was already
# reading. The GIL makes each operation atomic and does nothing for a sequence of them.
#
# Reentrant because finalisation calls into the alert path, which touches the same
# state; a plain Lock would deadlock the moment it did.
contact_lock = threading.RLock()

# Per-stage pipeline counters, so "is this receiver working" can be answered locally
# and without the cloud.
#
# The heartbeat proves the process is alive and the radios are configured. It cannot
# distinguish a receiver hearing nothing because the sky is empty from one whose
# capture socket stopped forwarding frames hours ago — both look like silence. Counting
# each stage separates them: frames arriving but nothing decoding is a decoder problem,
# nothing arriving at all is a radio problem.
pipeline_counters = {
    "frames_seen": {},          # protocol -> frames handed to a decoder
    "messages_decoded": {},     # protocol -> Remote ID messages successfully decoded
    "contacts_recorded": 0,     # consolidated detections written
    "positions_uploaded": 0,    # individual path points attached to those detections
    "enqueue_failures": 0,      # detections that could not be queued for upload
    "status_write_failures": 0, # heartbeats whose local status file could not be written
    "last_frame_at": {},        # protocol -> ISO time a frame last arrived
}

# What the previous heartbeat had already reported, so a fault is raised for failures
# happening *now* rather than for any failure ever seen. Without this a single lock
# contention would latch a fault until the process restarted, and an operator who
# learns to ignore a stuck warning is worse off than one with no warning at all.
reported_failures = {"enqueue_failures": 0, "status_write_failures": 0}

# Whether the upload queue is failing right now: the time of the first insert that failed
# since the last one that succeeded, or None. Held until an insert succeeds, see
# collect_radio_status.
queue_health = {"failing_since": None}


def count_frame(protocol):
    """One frame reached a decoder — whether or not it carried anything.

    Counting *every* frame is the whole point. This used to be incremented only after a
    Remote ID message had already been extracted, which made frames_seen a duplicate of
    messages_decoded and left the two silences it exists to separate looking identical:
    a dead radio and an empty sky both read as zero. On 2026-08-15 a receiver sat at
    zero for seventeen hours while every other signal reported healthy.

    Remote ID is rare; ordinary 2.4 GHz traffic is not. So a live radio now counts
    frames continuously — hundreds a second — and zero means the radio has stopped,
    while frames climbing with messages flat means an empty sky or a decoder fault.

    Deliberately split from count_decoded rather than taking a decoded flag: the two
    are counted at different places on the BLE path, and a single call doing both is
    what made it easy to count a frame twice.

    This is a hot path. The timestamp is stored as an epoch float and formatted only
    when the status file is written — strftime several hundred times a second is real
    work for a value nobody reads until then.
    """
    with contact_lock:
        pipeline_counters["frames_seen"][protocol] = \
            pipeline_counters["frames_seen"].get(protocol, 0) + 1
        pipeline_counters["last_frame_at"][protocol] = time.time()


def count_decoded(protocol):
    """A frame yielded a Remote ID message.

    May exceed frames_seen on BLE, and that is not a bug: one HCI event can batch
    several advertisers' reports, so a single frame can carry several messages.
    """
    with contact_lock:
        pipeline_counters["messages_decoded"][protocol] = \
            pipeline_counters["messages_decoded"].get(protocol, 0) + 1

# A drone's Wi-Fi MAC differs from its BLE MAC, so the same aircraft picked up on
# both transports would otherwise be logged twice as two unrelated contacts. Once a
# Basic ID message reveals the UAS ID (a real identity, transport-independent), key
# that drone's state by it instead and remember the mapping so later packets from
# either MAC land on the same entry.
transport_mac_to_key = {}
# Real transport MAC(s) per state key. Kept separate from the telemetry dict so the
# CSV/central-server "mac" field still carries actual hardware addresses even after a
# drone's state has been re-keyed to its UAS ID — a drone seen on both transports has
# two of them, and both are worth recording.
key_to_macs = {}
# Running tally of ODID messages behind each contact, kept out of the telemetry dict
# so it never gets mistaken for a decoded field.
key_to_msg_count = {}
# Strongest signal seen for each contact, same reasoning — it's a property of
# reception, not something the aircraft broadcast, so it must not sit in telemetry.
# Peak rather than latest: signal tracks distance, so the maximum over a pass is the
# closest approach, which is the figure that's comparable between antenna placements.
# A pass that ends far away would otherwise report a weak signal that says nothing
# about the receiver.
key_to_rssi = {}

# When each contact was first and last actually heard, as epoch seconds.
#
# detected_at used to be created when the alert fired, up to the full grace period
# after the frame arrived — so a detection could be stamped ten seconds late, and a
# contact could cross a minute or hour boundary it never crossed in the air. Tolerable
# for a chime, wrong for anything comparing receivers, grouping passes, or measuring
# closest approach.
key_to_first_seen = {}
key_to_last_seen = {}
# When the position a contact currently carries was decoded. Separate from last-seen,
# which moves on any frame: a Basic ID arriving after the final Location would drag the
# stamp past the coordinate it is meant to describe.
key_to_position_at = {}

# The individual positions this receiver has heard for each live contact, so our own
# flights carry a real path rather than a single end-of-pass point. Each detection we
# upload takes this buffer with it (see enqueue_detection); the server stores the points
# under the flight the detection joins, exactly like a feed-sourced track.
#
# Three bounds keep it honest. POSITION_BUFFER_SECONDS mirrors the server's
# FLIGHT_GAP_SECONDS (300s): points older than that belong to an earlier flight the
# server would split off, so they are pruned rather than smeared onto this one.
# LOCAL_PATH_MIN_INTERVAL thins the stream to about a point a second — a BLE advertiser
# re-sends its Location several times a second and a path does not need every copy.
# MAX_UPLOAD_POSITIONS caps the buffer so a long loiter can't grow it without limit; it
# matches the server's own per-detection MAX_POSITIONS so nothing we send is refused for
# length. The buffer is reclaimed on the expired-contact sweep in log_and_alert and
# migrated whole on a MAC->UAS-ID re-key, never cleared mid-cooldown — that is what
# carries a pass's earlier points into the next detection so the whole path survives.
key_to_positions = {}
POSITION_BUFFER_SECONDS = 300.0
LOCAL_PATH_MIN_INTERVAL = 1.0
MAX_UPLOAD_POSITIONS = 1000

def resolve_state_key(transport_mac):
    return transport_mac_to_key.get(transport_mac, transport_mac)

def merge_state(transport_mac, decoded):
    """Merges newly decoded fields into this drone's accumulated state, re-keying
    from transport MAC to UAS ID the first time we learn it. Returns the key.

    Runs under contact_lock: the re-key moves state, transports, counts, signal and
    timing between two keys, and another thread reading halfway through would see a
    contact that exists under neither.
    """
    with contact_lock:
        return _merge_state_locked(transport_mac, decoded)


def _merge_state_locked(transport_mac, decoded):
    key = resolve_state_key(transport_mac)
    state = drone_state.setdefault(key, {})
    state.update(decoded)
    key_to_macs.setdefault(key, set()).add(transport_mac)

    uas_id = state.get("uas_id")
    if uas_id and uas_id != "N/A" and key != uas_id:
        # Promote to a UAS-ID key, folding in anything already accumulated under
        # the other transport's MAC (or this one's, before the ID was known).
        merged = drone_state.pop(key, {})
        target = drone_state.setdefault(uas_id, {})
        target.update(merged)
        key_to_macs.setdefault(uas_id, set()).update(key_to_macs.pop(key, set()))
        key_to_msg_count[uas_id] = key_to_msg_count.get(uas_id, 0) + key_to_msg_count.pop(key, 0)
        # Earliest first-seen and latest last-seen survive the re-key: the contact is
        # the same aircraft, so its span must not restart because we learned its name.
        first = key_to_first_seen.pop(key, None)
        if first is not None:
            prior = key_to_first_seen.get(uas_id)
            key_to_first_seen[uas_id] = first if prior is None else min(prior, first)
        last = key_to_last_seen.pop(key, None)
        if last is not None:
            prior = key_to_last_seen.get(uas_id)
            key_to_last_seen[uas_id] = last if prior is None else max(prior, last)
        moved = key_to_position_at.pop(key, None)
        if moved is not None:
            prior = key_to_position_at.get(uas_id)
            key_to_position_at[uas_id] = moved if prior is None else max(prior, moved)
        # The path heard before the UAS ID was known moves with the contact. These
        # points predate anything under the ID key (we only had the MAC until now), so
        # fold them in and sort by capture time rather than assume an order — a drone on
        # both transports could have points under either key. Cap after, as everywhere.
        moved_points = key_to_positions.pop(key, None)
        if moved_points:
            target_points = key_to_positions.setdefault(uas_id, [])
            target_points.extend(moved_points)
            target_points.sort(key=lambda p: p["_t"])
            if len(target_points) > MAX_UPLOAD_POSITIONS:
                del target_points[:-MAX_UPLOAD_POSITIONS]
        carried = key_to_rssi.pop(key, None)
        if carried is not None:
            existing = key_to_rssi.get(uas_id)
            key_to_rssi[uas_id] = carried if existing is None else max(existing, carried)
        transport_mac_to_key[transport_mac] = uas_id
        # A live timer is never carried across a re-key. It was constructed with the
        # old key baked into its callback arguments, so moving the object left it
        # firing finalize_pending_alert() on a key whose state had just been popped:
        # the detection was silently dropped, and because the dead timer stayed
        # registered under the new key, every later packet from that aircraft saw
        # "already pending" and returned. One aircraft could be suppressed for the
        # life of the process.
        #
        # Cancelled instead, and left absent from pending_alert_timers so the caller
        # schedules a fresh one against the canonical key. That restarts the grace
        # period, which is the right behaviour anyway: the Basic ID that triggered the
        # re-key is new evidence worth waiting a moment on.
        with contact_lock:
            pending_alert_protocols.setdefault(uas_id, set()).update(
                pending_alert_protocols.pop(key, set()))
            stale = pending_alert_timers.pop(key, None)
            if stale is not None:
                stale.cancel()
        return uas_id
    return key

def finalize_pending_alert(key):
    # Held across the read of drone_state too: releasing between popping the timer and
    # reading the state let a capture thread re-key the contact in the gap, so
    # finalisation found nothing and the detection was lost.
    with contact_lock:
        pending_alert_timers.pop(key, None)
        protocols = pending_alert_protocols.pop(key, set())
        state = drone_state.get(key)
    if not state:
        return

    # Log the real hardware address(es) and every transport that contributed,
    # not the internal dedup key — that key is the UAS ID once identified.
    mac_set = key_to_macs.get(key, {key})
    macs = " + ".join(sorted(mac_set))
    protocol = " + ".join(sorted(protocols)) or "Remote ID"

    identity_source = "decoded"
    if state.get("uas_id") and state["uas_id"] != "N/A":
        for mac in mac_set:
            remember_identity(mac, state)
    else:
        # Nothing identifying decoded this pass — fall back to what this MAC told us
        # on an earlier pass, clearly marked as inferred rather than heard just now.
        remembered = lookup_identity(mac_set)
        if remembered:
            state = dict(state)
            state["uas_id"] = remembered["uas_id"]
            state["ua_type"] = remembered["ua_type"]
            state["id_type"] = remembered["id_type"]
            identity_source = "inferred-from-mac"

    log_and_alert(macs, protocol, state, dedup_key=key, identity_source=identity_source,
                  message_count=key_to_msg_count.get(key, 0),
                  rssi_dbm=key_to_rssi.get(key))


def _record_position_locked(key, decoded, received_at, protocol, rssi_dbm):
    """Append this frame's fix to the contact's path buffer. The caller holds
    contact_lock and has already checked that a position decoded this frame.

    The coordinate is re-coerced here rather than trusted: a non-numeric lat/lon is
    dropped so it can never reach a numeric column on the wire. Thinned to about one
    point a second, then age-bounded and capped — see key_to_positions. The point's
    shape matches the server's position contract exactly, with an internal "_t" (the
    capture epoch) that ages and orders the buffer and is stripped before upload."""
    lat = _number_or_none(decoded.get("lat"))
    lon = _number_or_none(decoded.get("lon"))
    if lat is None or lon is None:
        return
    buffer = key_to_positions.setdefault(key, [])
    if buffer and received_at - buffer[-1]["_t"] < LOCAL_PATH_MIN_INTERVAL:
        return
    observed_at = (datetime.fromtimestamp(received_at, timezone.utc)
                   .strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z')
    buffer.append({
        "observed_at": observed_at,
        "lat": lat,
        "lon": lon,
        "altitude_m": _number_or_none(decoded.get("altitude_m")),
        "height_m": _number_or_none(decoded.get("height_m")),
        "height_ref": _present(decoded.get("height_ref")),
        "speed_mps": _number_or_none(decoded.get("speed_mps")),
        "vertical_speed_mps": _number_or_none(decoded.get("vspeed_mps")),
        "heading_deg": _number_or_none(decoded.get("direction_deg")),
        "rssi_dbm": rssi_dbm,
        "message_type": protocol,
        "_t": received_at,
    })
    cutoff = received_at - POSITION_BUFFER_SECONDS
    drop = 0
    while drop < len(buffer) and buffer[drop]["_t"] < cutoff:
        drop += 1
    if drop:
        del buffer[:drop]
    if len(buffer) > MAX_UPLOAD_POSITIONS:
        del buffer[:-MAX_UPLOAD_POSITIONS]


def register_detection(transport_mac, decoded, protocol, message_count=1, rssi_dbm=None):
    """Shared entry point for every transport: merge what decoded, then schedule a
    single grace-period alert so more message types can roll in first.

    message_count is how many ODID messages this capture contributed — 1 for a BLE
    advertisement, up to 9 for a Wi-Fi Message Pack — accumulated per contact as a
    rough confidence signal (a hit backed by one message is far weaker evidence
    than one backed by fifteen).

    rssi_dbm is this capture's received signal strength, kept as the peak across the
    contact. Unlike everything else here it describes the receiver, not the aircraft,
    which is exactly why it's useful: it's the only measurement that says whether an
    antenna change helped, without waiting weeks for hit counts to diverge."""
    if not decoded:
        # Wait for at least one of the message types we decode before scheduling
        # anything — a hit shouldn't get logged as a bare MAC with every field N/A
        # just because the first packet we saw was an undecoded type.
        return

    received_at = time.time()
    with contact_lock:
        key = merge_state(transport_mac, decoded)
        key_to_first_seen.setdefault(key, received_at)
        key_to_last_seen[key] = received_at
        if decoded.get("lat") is not None:
            key_to_position_at[key] = received_at
            _record_position_locked(key, decoded, received_at, protocol, rssi_dbm)
        key_to_msg_count[key] = key_to_msg_count.get(key, 0) + message_count
        if rssi_dbm is not None:
            previous = key_to_rssi.get(key)
            key_to_rssi[key] = rssi_dbm if previous is None else max(previous, rssi_dbm)

    # Drop this key's cooldown entry once it has served its time. Testing presence
    # alone meant an expired entry suppressed the aircraft indefinitely: the only code
    # that expired entries lived in log_and_alert, which a suppressed key can never
    # reach, because being suppressed is exactly what stops a timer being scheduled.
    # On a quiet receiver seeing one aircraft repeatedly, the two-minute cooldown
    # became permanent.
    sent_at = sent_alert_tracker.get(key)
    if sent_at is not None and time.time() - sent_at >= ALERT_COOLDOWN:
        sent_alert_tracker.pop(key, None)

    with contact_lock:
        # Record every transport that contributed, even when a timer is already
        # pending — a drone heard on both BLE and Wi-Fi should say so.
        pending_alert_protocols.setdefault(key, set()).add(protocol)
        if key in sent_alert_tracker or key in pending_alert_timers:
            # Already alerted this cooldown window, or already waiting on a grace-
            # period timer that will pick up whatever more has decoded by the time
            # it fires — either way, this packet's contribution to state is enough.
            return
        timer = threading.Timer(PENDING_ALERT_GRACE_SECONDS, finalize_pending_alert, args=(key,))
        timer.daemon = True
        pending_alert_timers[key] = timer
        timer.start()

def check_packet_for_remote_id(packet_str):
    """Checks one buffered HCI event for the ASTM F3411 Remote ID BLE signature
    (AD Type 0x16, Service UUID 0xFFFA little-endian, AD Application Code 0x0D).

    An event can batch several advertisers' reports, so each is decoded on its own
    and registered against its own advertiser's address. Registering more than one
    detection per event matters both ways: pairing a payload with the wrong MAC
    merges telemetry into an unrelated contact (drone_state is keyed by transport MAC
    until a Basic ID reveals the UAS ID), and decoding only the first payload drops
    messages from exactly the brief contacts where every message counts."""
    # Matched against the parsed bytes, not the dump text: hcidump wraps an event
    # every 20 bytes, so a text search for the signature misses every event unlucky
    # enough to have a line break fall inside it.
    event = hcidump_event_bytes(packet_str)
    # Counted here, above the signature check. Every ordinary advertisement — phones,
    # watches, televisions — returns on the next line, and counting below it is what
    # left BLE unable to distinguish a dead adapter from a quiet sky.
    count_frame("BLE")
    if ODID_BLE_SERVICE_SIGNATURE not in event:
        return

    reports = parse_adv_reports(event)
    if not reports:
        # Not a report event this knows how to walk — scan the whole buffer, which is
        # what every event got before reports were walked individually.
        reports = [(None, event, None)]

    for address, adv_data, rssi_dbm in reports:
        msg = extract_odid_message(adv_data)
        if msg:
            count_decoded("BLE")
            register_detection(address or "BLE-REMOTE-ID-UNIT", decode_message(msg),
                               "BLE", 1, rssi_dbm=rssi_dbm)

def command_complete_status(output, ocf):
    """Status byte from the Command Complete event matching this command's opcode.

    Must actually find the event rather than reading the last byte printed. hcitool
    dumps every HCI event it sees while waiting, and with extended scanning enabled
    the controller is emitting a torrent of advertising reports — so "last token of
    stdout" lands on a byte of somebody's advertisement. That misread a successful
    command as status 0x38 and demoted the radio to legacy scanning, losing Long
    Range coverage, while the same command run by hand returned 0x00.

    Command Complete (0x0e) payload is: num_allowed_cmd_packets, opcode low byte,
    opcode high byte, status. Opcode is (OGF << 10) | OCF, and every command here is
    OGF 0x08, so matching the opcode is what ties the status to *this* command."""
    opcode = (0x08 << 10) | int(ocf, 16)
    want = (f"{opcode & 0xFF:02X}", f"{opcode >> 8:02X}")
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if "HCI Event: 0x0e" not in line or i + 1 >= len(lines):
            continue
        parts = lines[i + 1].split()
        if len(parts) >= 4 and (parts[1].upper(), parts[2].upper()) == want:
            return parts[3].upper()
    return None


def hci_command(ocf_bytes, description, warn=True):
    """Runs a raw HCI command and reports whether the controller accepted it.
    Status 00 is success.

    warn=False for commands whose failure is expected and harmless, so a routine
    no-op doesn't read like a hardware fault in the log."""
    try:
        out = subprocess.run(privileged(["hcitool", "-i", BLE_INTERFACE, "cmd", "0x08"] + ocf_bytes),
                             capture_output=True, text=True, timeout=10).stdout
        status = command_complete_status(out, ocf_bytes[0])
        ok = status == "00"
        if not ok and warn:
            print(f"⚠️ BLE: {description} rejected by controller "
                  f"(status {status or 'no Command Complete seen'})")
        return ok
    except Exception as e:
        print(f"⚠️ BLE: {description} failed: {e}")
        return False

def start_ble_scanning():
    """Enables Bluetooth 5 extended scanning across both 1M and Coded (Long Range)
    PHYs, falling back to legacy scanning on controllers that don't support it.

    ASTM F3411 permits Bluetooth 5 Long Range as a transmit method, and a drone using
    it is invisible to legacy `hcitool lescan` — which is what this used to do, so
    anything transmitting on the Coded PHY went unheard.

    This was originally written to explain why no Wing aircraft was ever captured
    locally despite the co-located DroneSight receiver seeing them regularly. That
    was the wrong diagnosis: Wing doesn't broadcast over Bluetooth here at all. Every
    Wing track that receiver has logged carries a `wifi:` correlation ID and every
    Amazon track a `ble:` one, so the Wing gap was always a Wi-Fi coverage problem
    (see wifi_remote_id.py). Extended scanning is still correct — it's the only way
    to hear Long Range at all — it just isn't what was missing.

    Note a BT5 controller reports *all* advertising as extended (0x0D) once extended
    scanning is on, including legacy advertisers, so this doesn't lose legacy coverage
    — but the parser has to accept 0x0D, which it now does."""
    # Clear whatever the last run left behind, since scanning is controller state and
    # outlives the process that started it — systemd's SIGTERM kills this one without
    # unwinding to stop_ble_scanning().
    #
    # Both kinds have to go. A leftover *legacy* scanner is the nastier case: the
    # fallback below launches `hcitool lescan` as a background process that survives
    # the restart, and legacy scanning makes the controller reject LE Set Extended
    # Scan Enable with Command Disallowed — so one fallback to legacy traps every
    # subsequent start in legacy forever. Killing the process is deliberately how
    # that's cleared rather than a raw legacy-disable HCI command, which was observed
    # to wedge this adapter badly enough that it re-enumerated.
    stop_stray_scanners()
    # Killing the process is not enough: legacy scanning is controller state and
    # survives whatever started it, which is why a single fallback used to trap every
    # later start in legacy forever. HCI_Reset clears it. Deliberately a reset rather
    # than a raw LE Set Scan Enable disable, which was observed to wedge this adapter
    # badly enough that it re-enumerated as a different hciN.
    subprocess.run(privileged(["hciconfig", BLE_INTERFACE, "reset"]),
                   capture_output=True, timeout=15)
    time.sleep(1)
    hci_command(["0x0042", "00", "00", "00", "00", "00", "00"],
                "extended scan disable", warn=False)
    # LE Set Extended Scan Parameters: own_addr=public, no filter policy,
    # PHYs = 1M | Coded (0x05), then passive scan + interval/window per PHY.
    params_ok = hci_command(
        ["0x0041", "00", "00", "05", "00", "10", "00", "10", "00", "00", "10", "00", "10", "00"],
        "extended scan parameters")
    # LE Set Extended Scan Enable: enable, keep duplicates, no duration/period limit.
    enable_ok = params_ok and hci_command(
        ["0x0042", "01", "00", "00", "00", "00", "00"], "extended scan enable")

    if enable_ok:
        radio_state["ble_mode"] = "extended"
        print("📡 BLE: extended scanning active (1M + Coded PHY / Long Range)")
        return
    radio_state["ble_mode"] = "legacy"
    print("📡 BLE: falling back to legacy scanning (no Bluetooth 5 Long Range coverage)")
    subprocess.Popen(privileged(["hcitool", "-i", BLE_INTERFACE, "lescan", "--duplicates", "--passive"]),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def stop_ble_scanning():
    hci_command(["0x0042", "00", "00", "00", "00", "00", "00"], "extended scan disable")

def parse_ble_remote_id():
    """Forces hci0 into a permanent, unbroken streaming mode to catch fast-moving targets."""
    # bluetoothd is masked (it fights hcitool over scan parameters), which also means
    # nothing else brings the adapter up after boot — do it ourselves before scanning.
    subprocess.run(privileged(["hciconfig", BLE_INTERFACE, "up"]), capture_output=True, timeout=15)
    time.sleep(1.0)

    start_ble_scanning()

    # Launch a continuous system stream pipe task
    cmd = privileged(["hcidump", "-i", BLE_INTERFACE, "-R"])
    try:
        # HARDWARE WARM-UP CUSHION: Gives the StarTech USB adapter ample time to bind before stream capture
        time.sleep(2.0)  
        
        # FIXED: Pass unbuffered raw streaming parameters to keep the pipe open permanently
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        # Held so the heartbeat can poll the actual process rather than trust a flag.
        radio_state["ble_stream"] = process

        # FIXED: Robust direct stream byte loop prevents EOF dropout crashes
        # hcidump -R starts each HCI event with "> " and wraps its bytes across
        # indented continuation lines, so a signature can straddle a line break —
        # buffer the full event before searching it.
        packet_buffer = ""
        while True:
            line = process.stdout.readline()
            if not line:
                if process.poll() is not None:
                    stderr_output = process.stderr.read().decode('utf-8', errors='ignore').strip()
                    raise RuntimeError(f"hcidump exited (code {process.returncode}): {stderr_output or 'no output'}")
                # Catch empty radio buffer states safely and wait for next active burst frame
                time.sleep(0.1)
                continue

            # Decodes raw incoming buffer packets into string profiles
            line_str = line.decode('utf-8', errors='ignore')

            if line_str.startswith('>'):
                if packet_buffer:
                    check_packet_for_remote_id(packet_buffer)
                packet_buffer = line_str
            else:
                packet_buffer += line_str

    except Exception as e:
        print(f"⚠️ Radio Stream Hiccup: {e}")
    finally:
        if 'process' in locals():
            process.terminate()
            process.wait()
        # Extended scanning is controller state, not a process — killing hcidump
        # doesn't stop it, so turn it off explicitly.
        stop_ble_scanning()
        stop_stray_scanners()

def log_and_alert(icao_hex, protocol, telemetry=None, dedup_key=None, identity_source="decoded",
                  message_count=0, rssi_dbm=None):
    """Saves verified hits to CSV and plays a local audio chime.

    icao_hex is the real transport MAC(s), for display/logging. dedup_key is the
    internal identity used for cooldown bookkeeping — the same drone's UAS ID once
    known, so a drone seen on both BLE and Wi-Fi shares one cooldown rather than
    alerting once per transport. They differ, so don't collapse them.

    identity_source records whether uas_id/ua_type were actually decoded on this pass
    ("decoded") or recovered from an earlier sighting of the same MAC
    ("inferred-from-mac"), so downstream never presents an inference as a measurement."""
    global last_audio_time
    telemetry = telemetry or {}
    dedup_key = dedup_key or icao_hex
    # Snapshot the path buffer for this contact before anything below can prune it, and
    # strip the internal "_t" that only served to age and order the buffer. Taken even
    # on a run that turns out to be mid-cooldown (it returns below without uploading) —
    # the copy is cheap and keeps this read next to the key it belongs to.
    with contact_lock:
        positions = [{k: v for k, v in point.items() if k != "_t"}
                     for point in key_to_positions.get(dedup_key, ())]
    # UTC ISO format matches the DroneSight cloud timestamps so the dashboard can
    # convert both consistently to the viewer's local time.
    # When the position this row carries was decoded — not when the contact began.
    #
    # A contact is logged once per cooldown and carries the telemetry it accumulated over
    # the whole pass, so its coordinate is the last one heard. Stamping that with the
    # first frame's time paired a position from the end of a pass with a clock reading
    # from the start of it, and the row claimed the aircraft was somewhere it would not
    # reach for several more seconds.
    #
    # Nothing on one receiver contradicts it. It surfaced only where a second receiver
    # reported the same passes per advertisement: across four of them these rows sat
    # 40-68% of the way through by time but 50-138% of the way by position, two of them
    # past the far end of the other receiver's track. The drawn line jumped forward to
    # the stray row and back again, twice per row.
    #
    # A row with no position keeps first-seen: it has nothing to be inconsistent with,
    # and that is still the honest answer for when it was heard. Falls back to now only
    # if nothing recorded a receive time, which would mean this was reached outside the
    # normal capture path.
    heard_at = (key_to_position_at.get(dedup_key)
                if telemetry.get("lat") is not None else None)
    if heard_at is None:
        heard_at = key_to_first_seen.get(dedup_key)
    stamped = (datetime.fromtimestamp(heard_at, timezone.utc) if heard_at
               else datetime.now(timezone.utc))
    timestamp = stamped.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

    current_time = time.time()
    if dedup_key in sent_alert_tracker:
        if current_time - sent_alert_tracker[dedup_key] < ALERT_COOLDOWN:
            return

    # Drop entries that have already cleared their cooldown so the trackers don't grow forever
    for tracked_key in [h for h, t in sent_alert_tracker.items() if current_time - t >= ALERT_COOLDOWN]:
        del sent_alert_tracker[tracked_key]
        drone_state.pop(tracked_key, None)
        key_to_msg_count.pop(tracked_key, None)
        key_to_rssi.pop(tracked_key, None)
        key_to_first_seen.pop(tracked_key, None)
        key_to_last_seen.pop(tracked_key, None)
        key_to_position_at.pop(tracked_key, None)
        key_to_positions.pop(tracked_key, None)
        for mac in key_to_macs.pop(tracked_key, set()):
            transport_mac_to_key.pop(mac, None)

    uas_id = telemetry.get("uas_id", "N/A")
    ua_type = telemetry.get("ua_type", "N/A")
    lat = telemetry.get("lat", "N/A")
    lon = telemetry.get("lon", "N/A")
    altitude_m = _csv_value(telemetry.get("altitude_m"))
    speed_mps = telemetry.get("speed_mps", "N/A")
    operator_lat = telemetry.get("operator_lat", "N/A")
    operator_lon = telemetry.get("operator_lon", "N/A")
    operator_altitude_m = telemetry.get("operator_altitude_m", "N/A")
    altitude_ref = telemetry.get("altitude_ref", "N/A")
    operator_location_type = telemetry.get("operator_location_type", "N/A")
    rssi = "N/A" if rssi_dbm is None else rssi_dbm
    height_m = _csv_value(telemetry.get("height_m"))
    height_ref = telemetry.get("height_ref", "N/A")

    with open(LOG_FILE, mode='a', newline='') as f:
        writer = csv.writer(f)
        # Appended, never reordered — older rows are shorter and readers index by
        # position, so a new column has to land on the end.
        writer.writerow([timestamp, icao_hex, protocol, uas_id, ua_type, lat, lon, altitude_m, speed_mps,
                          operator_lat, operator_lon, operator_altitude_m, identity_source,
                          message_count, altitude_ref, operator_location_type, rssi,
                          height_m, height_ref])

    # Queued locally regardless of central server reachability/claim status — the
    # background sync thread drains this whenever it can, see central_sync_loop().
    enqueue_detection(icao_hex, protocol, telemetry, timestamp, identity_source, message_count,
                      rssi_dbm, positions=positions)
    if positions:
        with contact_lock:
            pipeline_counters["positions_uploaded"] += len(positions)

    inferred_note = " [identity inferred from earlier sighting]" if identity_source != "decoded" else ""
    signal_note = "" if rssi_dbm is None else f" [{rssi_dbm} dBm]"
    print(f"🎯 [MATCH] {protocol} Alert! Target: {icao_hex} ({ua_type}) "
          f"[{message_count} msg]{signal_note}{inferred_note}")

    if time.time() - last_audio_time > AUDIO_COOLDOWN:
        last_audio_time = time.time()
        play_audio_alert()

    with contact_lock:
        pipeline_counters["contacts_recorded"] += 1
    sent_alert_tracker[dedup_key] = current_time
    for single in protocol.split("+"):
        radio_state["last_detection_at"][single.strip()] = timestamp

def wifi_capture_loop():
    """Wi-Fi Remote ID capture, in its own thread. Restarts on error rather than
    dying silently — a Wi-Fi problem must never take down BLE capture."""
    def on_detection(mac, telemetry, protocol, count, rssi):
        # Counting moved to on_frame below, which fires for every frame rather than
        # only the ones carrying Remote ID. Counting here as well would double-count
        # exactly the frames that matter most.
        register_detection(mac, telemetry, protocol, count, rssi_dbm=rssi)

    def on_frame(decoded):
        count_frame("Wi-Fi")
        if decoded:
            count_decoded("Wi-Fi")

    while True:
        try:
            wifi_remote_id.capture(
                WIFI_INTERFACE,
                on_detection,
                channels=WIFI_CHANNELS,
                on_frame=on_frame,
            )
        except Exception as e:
            print(f"⚠️ Wi-Fi capture error on {WIFI_INTERFACE} (retrying in 10s): {e}")
        time.sleep(10)

# --- INITIALIZATION ENGINE ---
# Guarded so importing this module is safe. Without it, `import radio_tracker` — to
# reuse a decoder in a test or a one-off script — silently starts a *second* tracker:
# claims the HCI socket, opens its own hcidump, and on the way out runs
# `killall hcidump`, which kills the real service's capture pipe too. That happened
# twice while working on this file, the second time taking the running service down
# with it. The decoders are worth importing on their own; starting the radios is what
# should require actually running this.

def stop_stray_scanners():
    """Stops hcitool/hcidump processes that are scanning *our* adapter.

    Previously a blanket `killall hcidump hcitool`, which reaches every process on the
    host — including another receiver, a packet capture someone is running, or a second
    copy of this project on a different adapter. Matched on the interface instead, so
    this only ever stops work that would contend with the radio we are about to
    configure.
    """
    try:
        listing = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True,
                                 text=True, timeout=10).stdout
    except Exception as e:
        print(f"⚠️ Could not inspect running processes: {e}")
        return
    own = str(os.getpid())
    for line in listing.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        pid, command = parts
        if pid == own or not any(tool in command for tool in ("hcitool", "hcidump")):
            continue
        # Only processes bound to this adapter. A tool invoked without -i defaults to
        # the first adapter, which is ours on a single-adapter host.
        targeted = f"-i {BLE_INTERFACE}" in command or "-i " not in command
        if not targeted:
            continue
        try:
            killed = subprocess.run(["kill", pid], capture_output=True, text=True, timeout=5)
        except Exception:
            continue
        if killed.returncode == 0:
            print(f"🧹 Stopped stray scanner on {BLE_INTERFACE}: pid {pid}")
        else:
            # Said out loud rather than swallowed, because a service that is no longer
            # root cannot signal a root-owned process — and that is exactly what is
            # left behind by an install that has just switched users. The stray holds
            # the adapter, our capture hears nothing, and the only clue used to be a
            # line claiming we had stopped it.
            detail = (killed.stderr or "").strip() or "not permitted"
            print(f"⚠️ Stray scanner on {BLE_INTERFACE} (pid {pid}) is not ours to stop: "
                  f"{detail} — clear it with: sudo kill {pid}")


def ble_capture_loop():
    """Keeps BLE capture running across adapter disappearances.

    Unplugging the dongle ends the hcidump stream, which used to return straight out
    of main() — the process exited cleanly, so systemd's Restart=on-failure saw
    nothing to restart and the tracker simply stopped. Swapping a USB cable killed
    capture until someone noticed by hand.

    Re-detects the adapter on each attempt rather than reusing the name: a dongle
    that is replugged frequently comes back on a different hciN, so retrying the old
    one would fail forever with working hardware attached."""
    global BLE_INTERFACE
    while True:
        BLE_INTERFACE = detect_ble_interface()
        try:
            parse_ble_remote_id()
        except Exception as e:
            print(f"⚠️ BLE capture error on {BLE_INTERFACE}: {e}")
        print(f"⚠️ BLE: capture on {BLE_INTERFACE} stopped; retrying in "
              f"{BLE_RETRY_SECONDS}s")
        time.sleep(BLE_RETRY_SECONDS)


def main():
    print("🛰️ Booting High-Performance Tri-Core BLE Core...")
    # Before anything opens a socket or claims an identity: an interrupted migration is
    # cheap to fix and expensive to run past.
    refuse_if_credentials_stranded()
    print(f"📋 BLE interface: {BLE_INTERFACE}")
    # Printed because "it runs as root" stopped being a safe assumption, and the two
    # ways this goes wrong — no capability, or state in a directory we cannot write —
    # are both invisible until a write fails much later.
    print(f"📋 Running as uid {os.geteuid()}, "
          f"{'holding CAP_NET_RAW' if HAS_NET_RAW else 'no CAP_NET_RAW (helpers via sudo)'}")
    print(f"📋 State directory: {STATE_DIR}")
    radio_state["started_at"] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

    threading.Thread(target=central_sync_loop, daemon=True).start()
    threading.Thread(target=heartbeat_loop, args=(get_credentials(),),
                     daemon=True).start()

    if WIFI_INTERFACE and os.path.exists(f"/sys/class/net/{WIFI_INTERFACE}"):
        global WIFI_CAPTURING
        WIFI_CAPTURING = True
        print(f"📶 Wi-Fi Remote ID interface: {WIFI_INTERFACE} (monitor mode, "
              f"channels {', '.join(str(c) for c in WIFI_CHANNELS)})")
        threading.Thread(target=wifi_capture_loop, daemon=True).start()
    elif WIFI_INTERFACE:
        # Named but not present — a receiver with no monitor adapter (or one that has not
        # been provisioned). Run BLE-only quietly instead of spinning the capture loop.
        print(f"📶 Wi-Fi: interface {WIFI_INTERFACE} not present — Wi-Fi capture off, "
              f"running BLE-only. Plug in the adapter and `sudo ./provision.sh {WIFI_INTERFACE}`.")

    try:
        # Retries rather than returning, so a replugged adapter is picked back up.
        ble_capture_loop()
    except KeyboardInterrupt:
        print("\n[!] Shutting down drone monitoring loop cleanly.")
        stop_ble_scanning()
        stop_stray_scanners()


if __name__ == "__main__":
    main()
