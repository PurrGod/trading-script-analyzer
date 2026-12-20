import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from gex_replay_window import in_session_open  # noqa: E402


def test_pre_open_frames_are_excluded():
    assert not in_session_open("2026-11-16T01:37:51.461625-05:00")
    assert not in_session_open("2026-11-16T09:29:59-05:00")


def test_open_and_after_are_included():
    assert in_session_open("2026-11-16T09:30:00-05:00")
    assert in_session_open("2026-11-16T09:30:01.342601-05:00")
    assert in_session_open("2026-11-16T15:59:00-05:00")


def test_offsets_are_converted_to_et():
    # 13:25 UTC on Nov 16 is 08:25 ET (EST), so it is pre-open.
    assert not in_session_open("2026-11-16T13:25:00+00:00")
    # 14:31 UTC is 09:31 ET.
    assert in_session_open("2026-11-16T14:31:00+00:00")


def test_unparseable_stamp_is_excluded():
    assert not in_session_open("not-a-time")
