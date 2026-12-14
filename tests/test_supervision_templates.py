from pathlib import Path
import plistlib
import re

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def test_macos_launchd_plist_template_is_valid_and_safe():
    plist_path = SCRIPTS_DIR / "com.aegisroute.context.plist.example"
    raw = plist_path.read_bytes()
    data = plistlib.loads(raw)

    assert data["Label"] == "com.aegisroute.context"
    args = data["ProgramArguments"]
    assert args[0].endswith("/aegis")
    assert args[1:5] == ["context", "capture", "start", "codex"]
    assert "--foreground" in args
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] == {"SuccessfulExit": False}
    assert data["Umask"] == 0o077
    assert "YOUR_USER" in data["StandardOutPath"]
    assert "YOUR_USER" in data["StandardErrorPath"]


def test_systemd_user_templates_enforce_umask_and_strip_provider_keys():
    capture_unit = (SCRIPTS_DIR / "aegis-route-capture.service.example").read_text(encoding="utf-8")
    remote_unit = (SCRIPTS_DIR / "aegis-route-context.service.example").read_text(encoding="utf-8")

    for content in (capture_unit, remote_unit):
        assert "UMask=0077" in content
        assert "UnsetEnvironment=" in content
        assert "OPENAI_API_KEY" in content
        assert "ANTHROPIC_API_KEY" in content
        assert re.search(r"ExecStart=\S+", content)

    assert "context capture start codex --foreground" in capture_unit
    assert "-m aegis.context.remote collect" in remote_unit
