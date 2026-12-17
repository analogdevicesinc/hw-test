from hw_tests.kselftest import markdown, parse_ktap, plan

OUTPUT = """\
TAP version 13
1..3
# timeout set to 45
# selftests: rtc: rtctest
# not ok 2 rtc.alarm_alm_set
not ok 1 selftests: rtc: rtctest # exit=1
# selftests: timers: raw_skew
not ok 2 selftests: timers: raw_skew # TIMEOUT 45 seconds
# selftests: devices/error_logs: test.py
ok 3 selftests: devices/error_logs: test.py # SKIP no python
"""


def test_parse_ktap():
    results = parse_ktap(OUTPUT.splitlines())
    assert [(r.collection, r.name, r.status, r.reason) for r in results] == [
        ("rtc", "rtctest", "fail", "exit=1"),
        ("timers", "raw_skew", "timeout", "TIMEOUT 45 seconds"),
        ("devices/error_logs", "test.py", "skip", "no python"),
    ]
    assert results[0].log == ["not ok 2 rtc.alarm_alm_set"]


CATALOG = {
    "rtc": {},
    "timers": {"skip": "slow"},
    "mm": {},
}


def test_plan():
    reasons = {name: reason for name, _, reason in plan(CATALOG, {"rtc", "timers"})}
    assert reasons == {"rtc": "", "timers": "slow", "mm": "not built"}
    reasons = {name: reason for name, _, reason in plan(CATALOG, {"rtc", "timers"}, only=["timers"])}
    assert reasons == {"rtc": "not selected", "timers": "", "mm": "not selected"}


def test_markdown():
    planned = plan(CATALOG, {"rtc", "timers"}, only=["rtc", "timers", "mm"])
    results = {"rtc": parse_ktap(OUTPUT.splitlines())[:1]}
    text = markdown("sc598 ezkit", "6.18", planned, results, {"timers": "did not complete"}, {"rtc": 12.5, "timers": 300})
    assert text.startswith("## kselftest on sc598 ezkit: FAIL\n")
    assert "| `rtc` | FAIL | 0/1 | 12s |" in text
    assert "| `timers` | ERROR: did not complete |  | 300s |" in text
    assert "| `mm` | not run: not built | | |" in text
    assert "<summary>FAIL <code>rtc: rtctest</code> exit=1</summary>" in text
