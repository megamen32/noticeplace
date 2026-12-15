"""Published installer stages without activating or changing state."""
import os
from pathlib import Path
import subprocess
from test_r40_deploy_publication import publication, mesh_candidate

ROOT = Path(__file__).resolve().parents[1]


def test_stage_preserves_installed_release_units_and_state(tmp_path):
    root = tmp_path / "root"
    env = {**os.environ, "NOTICEPLACE_DESTDIR": str(root), "NOTICEPLACE_SOURCE_MODE": "tree"}
    deploy = str(ROOT / "deploy/noticeplace")
    subprocess.run([deploy, "install", "--no-start"], cwd=ROOT, env=env, check=True, capture_output=True)
    active = root / "opt/noticeplace"
    before = os.readlink(active)
    metadata = root / "var/lib/noticeplace-deploy/current-release"
    unit = root / "etc/systemd/system/notification-center.service"
    state = root / "var/lib/notification-center/state.sqlite"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes(b"synthetic-durable-state")
    before_metadata, before_unit = metadata.read_bytes(), unit.read_bytes()
    result = subprocess.run([deploy, "stage"], cwd=ROOT, env=env, text=True, capture_output=True, check=True)
    staged = [p for p in (root / "opt/noticeplace-releases").iterdir() if p.is_dir() and str(p) != before]
    assert len(staged) == 1
    assert (staged[0] / "bin/notify-center").is_file()
    assert str(staged[0]) in result.stdout
    assert os.readlink(active) == before
    assert metadata.read_bytes() == before_metadata
    assert unit.read_bytes() == before_unit
    assert state.read_bytes() == b"synthetic-durable-state"
    assert not (root / "opt/noticeplace-releases/previous").exists()


def test_mesh_stage_checks_published_tag_and_preserves_active_wiring(publication):
    source, _, _, root, env, script = publication
    previous, revision = mesh_candidate(publication)
    units = root / "etc/systemd/system"
    override = units / "noticeplace-mesh-api.service.d/98-managed-release.conf"
    override.parent.mkdir(parents=True)
    override.write_text("existing production unit\n")
    command = [str(script), "stage"]
    result = subprocess.run(command, cwd=source, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "Verified published source: " + revision in result.stdout
    assert (root / "opt/noticeplace").resolve() == previous
    assert override.read_text() == "existing production unit\n"
    assert not (root / "opt/noticeplace-releases/previous").exists()
    releases = set((root / "opt/noticeplace-releases").iterdir())
    assert len(releases) == 2
    env["NOTICEPLACE_EXPECTED_RELEASE"] = str(previous) + "-stale"
    refused = subprocess.run(command, cwd=source, env=env, capture_output=True, text=True, timeout=15)
    assert refused.returncode != 0
    assert (root / "opt/noticeplace").resolve() == previous
    assert set((root / "opt/noticeplace-releases").iterdir()) == releases
