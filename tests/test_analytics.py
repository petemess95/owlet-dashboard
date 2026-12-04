from app.analytics import build_insights, build_rollups, duration_cap, sleep_state_label
from app.models import normalize_reading


def _reading(timestamp: str, *, hr=120, spo2=96, movement=0, sleep_state=1, skin_temp=32):
    return normalize_reading(
        {
            "heart_rate": hr,
            "oxygen_saturation": spo2,
            "movement": movement,
            "sleep_state": sleep_state,
            "last_updated": timestamp,
            "battery": 100,
            "skin_temperature": skin_temp,
        },
        device_serial="AC123",
    )


# Most fixtures here are spaced minutes apart, which only reads as continuous
# at the 5-minute poll setting; the default 5 s cadence caps intervals at 90 s.
SLOW = duration_cap(300)


def test_sleep_state_labels_match_known_owlet_codes():
    assert sleep_state_label("0") == "inactive"
    assert sleep_state_label("1") == "awake"
    assert sleep_state_label("8") == "light sleep"
    assert sleep_state_label("15") == "deep sleep"
    assert sleep_state_label("99") == "state 99"


def test_build_rollups_computes_hourly_averages_and_duration_estimates():
    readings = [
        _reading("2026-07-03T10:00:00Z", hr=100, spo2=93, sleep_state=8, skin_temp=31),
        _reading("2026-07-03T10:05:00Z", hr=110, spo2=94, sleep_state=15, skin_temp=33),
        _reading("2026-07-03T10:10:00Z", hr=120, spo2=96, sleep_state=1, skin_temp=34),
        _reading("2026-07-03T11:00:00Z", hr=120, spo2=96, sleep_state=1, skin_temp=34),
        _reading("2026-07-03T11:05:00Z", hr=130, spo2=98, sleep_state=1, skin_temp=36),
    ]

    rollups = build_rollups(readings, bucket="hour", max_gap_seconds=SLOW)

    assert [row["bucket_label"] for row in rollups] == ["Jul 3, 10 AM", "Jul 3, 11 AM"]
    assert rollups[0]["avg_heart_rate"] == 110
    assert rollups[0]["avg_oxygen_saturation"] == 94.33
    assert rollups[0]["min_oxygen_saturation"] == 93
    assert rollups[0]["avg_skin_temperature"] == 32.67
    assert rollups[0]["min_skin_temperature"] == 31
    assert rollups[0]["max_skin_temperature"] == 34
    assert rollups[0]["sleep_seconds"] == 600
    # 10:10 -> 11:00 exceeds the cap: the cap is credited, the rest is a gap.
    assert rollups[0]["awake_seconds"] == SLOW
    assert rollups[0]["unmeasured_seconds"] == 3000 - SLOW
    assert rollups[1]["awake_seconds"] == 300
    assert rollups[1]["max_movement"] == 0
    assert rollups[1]["movement_seconds"] == 0
    assert rollups[1]["movement_samples"] == 0
    assert rollups[1]["movement_awake_threshold"] == 10


def test_build_rollups_supports_requested_average_windows():
    readings = [
        _reading("2026-07-03T10:04:00Z", hr=100, spo2=93),
        _reading("2026-07-03T10:06:00Z", hr=110, spo2=94),
        _reading("2026-07-03T16:10:00Z", hr=120, spo2=96),
        _reading("2026-07-03T23:55:00Z", hr=130, spo2=98),
    ]

    five_minute = build_rollups(readings, bucket="5m")
    six_hour = build_rollups(readings, bucket="6h")
    twelve_hour = build_rollups(readings, bucket="12h")

    assert [row["bucket_label"] for row in five_minute[:2]] == [
        "Jul 3, 10:00 AM",
        "Jul 3, 10:05 AM",
    ]
    assert [row["bucket_label"] for row in six_hour] == [
        "Jul 3, 6 AM",
        "Jul 3, 12 PM",
        "Jul 3, 6 PM",
    ]
    assert [row["bucket_label"] for row in twelve_hour] == ["Jul 3, 12 AM", "Jul 3, 12 PM"]


def test_build_insights_answers_breathing_trend_and_sleep_totals():
    readings = [
        _reading("2026-07-03T10:00:00Z", spo2=92, sleep_state=8),
        _reading("2026-07-03T10:05:00Z", spo2=93, sleep_state=15),
        _reading("2026-07-03T10:10:00Z", spo2=96, sleep_state=1),
        _reading("2026-07-03T10:15:00Z", spo2=97, sleep_state=1),
    ]

    insights = build_insights(readings, max_gap_seconds=SLOW)

    assert insights["latest"]["oxygen_saturation"] == 97
    assert insights["breathing"]["direction"] == "improving"
    assert insights["breathing"]["previous_avg_oxygen"] == 92.5
    assert insights["breathing"]["recent_avg_oxygen"] == 96.5
    assert insights["breathing"]["low_oxygen_samples"] == 0
    assert insights["sleep"]["sleep_seconds"] == 600
    assert insights["sleep"]["awake_seconds"] == 300
    assert insights["sleep"]["sleep_state_label"] == "awake"


def test_zero_vital_periods_are_excluded_from_rollups_and_insights():
    readings = [
        _reading("2026-07-03T10:00:00Z", hr=100, spo2=94, sleep_state=8),
        _reading("2026-07-03T10:05:00Z", hr=0, spo2=0, sleep_state=0),
        _reading("2026-07-03T10:10:00Z", hr=120, spo2=96, sleep_state=1),
        _reading("2026-07-03T10:15:00Z", hr=0, spo2=0, sleep_state=0),
    ]

    rollups = build_rollups(readings, bucket="hour", max_gap_seconds=SLOW)
    insights = build_insights(readings, max_gap_seconds=SLOW)

    assert rollups[0]["samples"] == 2
    assert rollups[0]["total_samples"] == 4
    assert rollups[0]["offline_samples"] == 2
    assert rollups[0]["avg_heart_rate"] == 110
    assert rollups[0]["avg_oxygen_saturation"] == 95
    assert rollups[0]["min_oxygen_saturation"] == 94
    assert rollups[0]["sleep_seconds"] == 300
    assert rollups[0]["awake_seconds"] == 300
    assert insights["count"] == 2
    assert insights["total_count"] == 4
    assert insights["offline_count"] == 2
    assert insights["breathing"]["avg_oxygen_saturation"] == 95
    assert insights["breathing"]["min_oxygen_saturation"] == 94


def test_build_rollups_counts_active_movement_as_awake_context():
    readings = [
        _reading("2026-07-03T10:00:00Z", movement=1, sleep_state=8),
        _reading("2026-07-03T10:05:00Z", movement=22, sleep_state=8),
        _reading("2026-07-03T10:10:00Z", movement=35, sleep_state=8),
        _reading("2026-07-03T10:15:00Z", movement=2, sleep_state=8),
    ]

    rollup = build_rollups(readings, bucket="hour", max_gap_seconds=SLOW)[0]

    assert rollup["sleep_seconds"] == 900
    assert rollup["awake_seconds"] == 0
    assert rollup["movement_seconds"] == 600
    assert rollup["movement_samples"] == 2
    assert rollup["max_movement"] == 35


def test_long_outage_gap_credits_only_the_cap():
    readings = [
        _reading("2026-07-03T10:00:00Z", hr=120, spo2=84, sleep_state=8),
        _reading("2026-07-03T10:20:00Z", hr=125, spo2=97, sleep_state=1),
    ]

    rollups = build_rollups(readings, bucket="5m")
    insights = build_insights(readings)

    # 90 s (the 5 s-cadence cap) is credited; the rest of the gap is offline.
    assert rollups[0]["sleep_seconds"] == 90
    assert rollups[0]["low_oxygen_seconds"] == 90
    assert rollups[0]["offline_seconds"] == 210
    assert rollups[0]["unmeasured_seconds"] == 210
    assert rollups[0]["measured_seconds"] == 90
    assert insights["sleep"]["sleep_seconds"] == 90
    # Buckets wholly inside the gap stay absent.
    assert len(rollups) == 2


def test_insights_stop_sleep_duration_at_offline_and_charging_rows():
    charging = normalize_reading(
        {
            "heart_rate": 120,
            "oxygen_saturation": 96,
            "sleep_state": 8,
            "charging": 1,
            "last_updated": "2026-07-03T10:01:00Z",
        },
        device_serial="AC123",
    )
    readings = [
        _reading("2026-07-03T10:00:00Z", hr=120, spo2=96, sleep_state=8),
        charging,
        _reading("2026-07-03T10:04:00Z", hr=120, spo2=96, sleep_state=8),
    ]

    insights = build_insights(readings)
    assert insights["sleep"]["sleep_seconds"] == 60


def test_rollups_clip_and_split_intervals_across_bucket_boundaries():
    readings = [
        _reading("2026-07-03T10:04:00Z", hr=120, spo2=85, sleep_state=8),
        _reading("2026-07-03T10:06:00Z", hr=125, spo2=97, sleep_state=1),
    ]

    rollups = build_rollups(readings, bucket="5m", max_gap_seconds=SLOW)
    assert [row["bucket_label"] for row in rollups] == ["Jul 3, 10:00 AM", "Jul 3, 10:05 AM"]
    assert rollups[0]["samples"] == 1
    assert rollups[0]["sleep_seconds"] == 60
    assert rollups[0]["critical_oxygen_seconds"] == 60
    assert rollups[1]["samples"] == 1
    assert rollups[1]["sleep_seconds"] == 60
    assert rollups[1]["critical_oxygen_seconds"] == 60


# --- Phase 1, items 8 and 7: per-device intervals and the cadence cap -------

def _sock(serial: str, ts, *, sleep_state=8, charging=0, spo2=96):
    return normalize_reading(
        {
            "heart_rate": 0 if charging else 120,
            "oxygen_saturation": 0 if charging else spo2,
            "sleep_state": sleep_state,
            "charging": charging,
            "last_updated": ts.isoformat(),
        },
        device_serial=serial,
    )


def _two_socks_interleaved():
    from datetime import UTC, datetime, timedelta

    start = datetime(2026, 7, 3, 22, 0, tzinfo=UTC)
    rows = []
    for i in range(120):  # 10 minutes of 5 s polling, both socks interleaved
        t = start + timedelta(seconds=5 * i)
        rows.append(_sock("A", t, sleep_state=0, charging=1))
        rows.append(_sock("B", t + timedelta(seconds=2), sleep_state=8))
    return rows


def test_duration_cap_scales_with_poll_interval():
    assert duration_cap(5) == 90
    assert duration_cap(300) == 915
    assert duration_cap(None) == 90


def test_two_socks_sleep_equals_each_socks_own_span():
    rows = _two_socks_interleaved()
    insights = build_insights(rows)
    # B's real span: 119 intervals of 5 s. A is charging and adds nothing.
    assert insights["sleep"]["sleep_seconds"] == 119 * 5
    rollups = build_rollups(rows, bucket="hour")
    assert sum(r["sleep_seconds"] for r in rollups) == 119 * 5
    assert sum(r["measured_seconds"] for r in rollups) == 119 * 5


def test_two_socks_challenge_durations_are_per_device():
    from app.oxygen_challenges import _state_durations

    rows = _two_socks_interleaved()
    assert _state_durations(rows)["sleep_seconds"] == 119 * 5


def test_outage_at_5s_poll_credits_only_cap():
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 7, 3, 10, 0, tzinfo=UTC)
    rows = [
        _sock("A", t0, sleep_state=8, spo2=84),
        _sock("A", t0 + timedelta(seconds=240), sleep_state=1, spo2=97),
    ]
    cap = duration_cap(5)
    rollup = build_rollups(rows, bucket="hour", max_gap_seconds=cap)[0]
    assert rollup["sleep_seconds"] == cap
    assert rollup["low_oxygen_seconds"] == cap
    assert rollup["offline_seconds"] == 240 - cap
    assert build_insights(rows, max_gap_seconds=cap)["sleep"]["sleep_seconds"] == cap


def test_300s_poll_with_jitter_still_credits():
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 7, 3, 10, 0, tzinfo=UTC)
    rows = [_sock("A", t0 + timedelta(seconds=301 * i), sleep_state=8) for i in range(4)]
    cap = duration_cap(300)
    rollup = build_rollups(rows, bucket="hour", max_gap_seconds=cap)[0]
    assert rollup["sleep_seconds"] == 3 * 301
    assert rollup["unmeasured_seconds"] == 0


def test_readiness_summary_is_per_sock():
    from datetime import UTC, datetime, timedelta

    from app.poller import _readiness_by_device

    start = datetime(2026, 7, 3, 9, 0, tzinfo=UTC)
    rows = []
    for i in range(240):  # 20 minutes at 5 s
        t = start + timedelta(seconds=5 * i)
        rows.append(_sock("A", t, sleep_state=1))
        rows.append(_sock("B", t + timedelta(seconds=2), sleep_state=8))
    rows.sort(key=lambda r: r.recorded_at)
    summary = _readiness_by_device(rows, duration_cap(5))
    assert set(summary) == {"A", "B"}
    awake_a, naps_a = summary["A"]
    awake_b, naps_b = summary["B"]
    assert awake_a == 239 * 5 and naps_a == []
    assert awake_b == 0 and len(naps_b) == 1
