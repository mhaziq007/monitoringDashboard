"""When will each disk be full? A straight line through its recent use.

Every node's disks are sampled once an hour into disk_log. For each disk, a
least-squares line is fitted to the samples of the last WINDOW_DAYS (only
those since its size last changed, so a resized disk starts over), and the
point where that line reaches the disk's size is its forecast.

A line needs enough to go on: at least MIN_SPAN_HOURS of samples. A disk
whose use is flat or shrinking has no forecast ("not filling up"), and so
does one growing too slowly to fill within a year. Bursty disks (backups
landing, logs rotating) average out over the window; the forecast says
"about", and the Devices page shows the rate it is based on.
"""

import sqlite3
from typing import Dict, List, Optional, Tuple

SAMPLE_EVERY = 3600          # seconds between samples of each disk
WINDOW_DAYS = 7              # the stretch of history the line is fitted to
MIN_SPAN_HOURS = 24          # less history than this gives no forecast
MIN_SAMPLES = 6
KEEP_DAYS = 30
HORIZON_DAYS = 365           # further out than this is reported as not filling up
WARN_DAYS = 7                # an alert fires when a disk will be full sooner than this
CLEAR_DAYS = 10              # and clears once the forecast is past this (or it stops filling)


def create_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS disk_log (
            hostname TEXT,
            mount TEXT,
            timestamp REAL,
            used REAL,
            total REAL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_disk_log_disk_time ON disk_log(hostname, mount, timestamp)")


def sample_rows(devices: Dict[str, dict], now: float, fresh_within: float) -> List[tuple]:
    """(hostname, mount, now, used, total) for each disk of each node that reported recently."""
    rows = []
    for host, device in devices.items():
        if now - device.get("last_seen", 0) > fresh_within:
            continue
        for disk in device.get("disks") or []:
            mount, used, total = disk.get("mount"), disk.get("used"), disk.get("total")
            if mount and isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
                rows.append((host, mount, now, float(used), float(total)))
    return rows


def record(db_path: str, rows: List[tuple], now: float):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executemany("INSERT INTO disk_log (hostname, mount, timestamp, used, total) VALUES (?, ?, ?, ?, ?)",
                             rows)
            conn.execute("DELETE FROM disk_log WHERE timestamp < ?", (now - KEEP_DAYS * 86400,))
    finally:
        conn.close()


def fit(samples: List[Tuple[float, float]]) -> Optional[float]:
    """Least-squares slope (bytes per second) of (time, used) samples."""
    n = len(samples)
    if n < 2:
        return None
    mean_t = sum(t for t, _ in samples) / n
    mean_u = sum(u for _, u in samples) / n
    var = sum((t - mean_t) ** 2 for t, _ in samples)
    if var == 0:
        return None
    return sum((t - mean_t) * (u - mean_u) for t, u in samples) / var


def forecast_disk(samples: List[Tuple[float, float, float]], now: float) -> dict:
    """samples: (timestamp, used, total), oldest first.

    {"status": "learning" | "stable" | "filling", "days_left", "full_at",
     "rate_per_day" (bytes), "based_on_hours"}."""
    window = [s for s in samples if s[0] >= now - WINDOW_DAYS * 86400]
    if window:
        total = window[-1][2]
        # Only samples at the disk's current size: a grown disk starts over.
        cut = 0
        for i, (_, _, size) in enumerate(window):
            if abs(size - total) > total * 0.001:
                cut = i + 1
        window = window[cut:]
    span_hours = (window[-1][0] - window[0][0]) / 3600 if window else 0
    result = {"status": "learning", "days_left": None, "full_at": None, "rate_per_day": None,
              "based_on_hours": round(span_hours, 1)}
    if len(window) < MIN_SAMPLES or span_hours < MIN_SPAN_HOURS:
        return result
    slope = fit([(t, u) for t, u, _ in window])
    if slope is None:
        return result
    rate = slope * 86400
    result["rate_per_day"] = rate
    t_last, used_last, total = window[-1]
    # Measured from the line at the latest sample, not the raw reading, so a
    # one-off spike does not swing the answer.
    mean_t = sum(t for t, _, _ in window) / len(window)
    mean_u = sum(u for _, u, _ in window) / len(window)
    used_now = mean_u + slope * (t_last - mean_t)
    free = total - max(used_now, used_last)
    if rate <= 0 or free / rate > HORIZON_DAYS:
        result["status"] = "stable"
        return result
    days = max(0.0, free / rate)
    result.update(status="filling", days_left=days, full_at=t_last + days * 86400)
    return result


def forecasts(db_path: str, now: float) -> Dict[str, Dict[str, dict]]:
    """{hostname: {mount: forecast}} for every disk sampled in the window."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT hostname, mount, timestamp, used, total FROM disk_log "
                            "WHERE timestamp >= ? ORDER BY hostname, mount, timestamp",
                            (now - WINDOW_DAYS * 86400,)).fetchall()
    finally:
        conn.close()
    grouped: Dict[Tuple[str, str], list] = {}
    for host, mount, t, used, total in rows:
        grouped.setdefault((host, mount), []).append((t, used, total))
    out: Dict[str, Dict[str, dict]] = {}
    for (host, mount), samples in grouped.items():
        out.setdefault(host, {})[mount] = forecast_disk(samples, now)
    return out
