from foundation.diagnosis_evidence import fault_signals


def test_fault_events_return_locations_without_private_text():
    text = "secret=private\nFATAL EXCEPTION: main\nam_anr: package\navc: denied\n"
    assert fault_signals(text) == [
        {"kind": "java_crash", "line": 2},
        {"kind": "anr", "line": 3},
        {"kind": "selinux_denial", "line": 4},
    ]


def test_fault_event_budget():
    assert len(fault_signals("FATAL EXCEPTION\n" * 100)) == 24
