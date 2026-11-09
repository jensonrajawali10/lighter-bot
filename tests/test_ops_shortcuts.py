import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import make_shortcuts  # noqa: E402


def test_startup_copy_goes_to_the_users_startup_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    lnk = tmp_path / "lbot-paper.lnk"
    lnk.write_bytes(b"lnk")
    out = make_shortcuts.to_startup(lnk)
    assert out == tmp_path / "appdata" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "lbot-paper.lnk"
    assert out.read_bytes() == b"lnk"


def test_make_refuses_off_windows(monkeypatch):
    monkeypatch.setattr(make_shortcuts.sys, "platform", "linux")
    with pytest.raises(SystemExit, match="deploy/linux"):
        make_shortcuts.make("x", "y")
