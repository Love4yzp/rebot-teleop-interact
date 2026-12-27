"""Offline tests for deploy/showroom.sh using a fake docker binary and spaced paths."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "showroom.sh"


def _make_fake_env(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    spaced = tmp_path / "dir with spaces"
    bin_dir = tmp_path / "bin"
    serial_dir = tmp_path / "serial by id"
    spaced.mkdir()
    bin_dir.mkdir()
    serial_dir.mkdir()
    (serial_dir / "usb-FakeSlave-if00").touch()
    (serial_dir / "usb-FakeLeader-if00").touch()

    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_DOCKER_LOG}"
if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then
  echo "${FAKE_COMPOSE_VERSION:-2.24.4}"
  exit 0
fi
if [[ "${1:-}" == "image" && "${2:-}" == "inspect" ]]; then
  exit "${FAKE_IMAGE_EXISTS:-1}"
fi
if [[ "${1:-}" == "compose" ]]; then
  for arg in "$@"; do
    if [[ "$arg" == "ps" ]]; then
      echo "NAME STATUS"
      echo "rebot-teleop-interact Up"
      exit 0
    fi
  done
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    empty_tcp = tmp_path / "tcp_empty"
    empty_tcp.write_text("  sl  local_address rem_address st\n", encoding="utf-8")
    docker_log = tmp_path / "docker.log"
    docker_log.write_text("", encoding="utf-8")
    return spaced, fake_docker, serial_dir, empty_tcp, docker_log


def _parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_setup_repeatable_preserves_values_mode_600_and_hides_secrets(tmp_path: Path) -> None:
    spaced, fake_docker, serial_dir, empty_tcp, docker_log = _make_fake_env(tmp_path)
    env_file = spaced / "arm showroom.env"
    slave = serial_dir / "usb-FakeSlave-if00"
    base_env = {
        **os.environ,
        "DOCKER_BIN": str(fake_docker),
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_COMPOSE_VERSION": "2.24.4",
        "SERIAL_BY_ID_DIR": str(serial_dir),
        "PROC_NET_TCP": str(empty_tcp),
        "PROC_NET_TCP6": str(empty_tcp),
    }

    res = subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--slave-port", str(slave), "--non-interactive"],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    data = _parse_env(env_file)
    assert data["SLAVE_PORT"] == str(slave)
    assert data["MASTER_PORT"] == "none"
    assert data["REBOT_ADMIN_TOKEN"].startswith("adm_")
    assert data["REBOT_TRIGGER_TOKEN"].startswith("trg_")
    combined = res.stdout + res.stderr
    assert data["REBOT_ADMIN_TOKEN"] not in combined
    assert data["REBOT_TRIGGER_TOKEN"] not in combined

    # Re-run setup with an existing file: must preserve existing values and enforce 600.
    env_file.chmod(0o644)
    res2 = subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--slave-port", "/dev/other", "--non-interactive"],
        capture_output=True,
        text=True,
        env=base_env,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert _parse_env(env_file) == data


def test_record_and_exhibit_toggle_master_port_only(tmp_path: Path) -> None:
    spaced, fake_docker, serial_dir, empty_tcp, docker_log = _make_fake_env(tmp_path)
    env_file = spaced / "arm.env"
    slave = serial_dir / "usb-FakeSlave-if00"
    leader = serial_dir / "usb-FakeLeader-if00"
    base_env = {
        **os.environ,
        "DOCKER_BIN": str(fake_docker),
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_COMPOSE_VERSION": "2.24.4",
        "SERIAL_BY_ID_DIR": str(serial_dir),
        "PROC_NET_TCP": str(empty_tcp),
        "PROC_NET_TCP6": str(empty_tcp),
    }

    subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--slave-port", str(slave), "--non-interactive"],
        check=True,
        env=base_env,
        capture_output=True,
    )
    before = _parse_env(env_file)

    # Selecting the slave's own port (directly or through a symlink) is refused.
    alias = tmp_path / "slave alias"
    alias.symlink_to(slave)
    for bad in (slave, alias):
        refused = subprocess.run(
            [str(SCRIPT), "record", "--env-file", str(env_file), "--master-port", str(bad), "--non-interactive"],
            check=False,
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert refused.returncode != 0
        assert "must differ from SLAVE_PORT" in refused.stderr
        assert _parse_env(env_file) == before

    rec = subprocess.run(
        [str(SCRIPT), "record", "--env-file", str(env_file), "--master-port", str(leader), "--non-interactive"],
        check=True,
        env=base_env,
        capture_output=True,
        text=True,
    )
    after_rec = _parse_env(env_file)
    assert after_rec["MASTER_PORT"] == str(leader)
    assert {k: v for k, v in after_rec.items() if k != "MASTER_PORT"} == {
        k: v for k, v in before.items() if k != "MASTER_PORT"
    }
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "REBOT_ADMIN_TOKEN" in rec.stdout
    assert before["REBOT_ADMIN_TOKEN"] not in rec.stdout
    assert "up" in rec.stdout

    # Idempotent exhibit restores MASTER_PORT=none without touching other keys.
    ex = subprocess.run(
        [str(SCRIPT), "exhibit", "--env-file", str(env_file)],
        check=True,
        env=base_env,
        capture_output=True,
        text=True,
    )
    after_ex = _parse_env(env_file)
    assert after_ex == before
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "up" in ex.stdout


def test_up_safety_gate_down_no_volumes_and_prereq_checks(tmp_path: Path) -> None:
    spaced, fake_docker, serial_dir, empty_tcp, docker_log = _make_fake_env(tmp_path)
    env_file = spaced / "arm.env"
    slave = serial_dir / "usb-FakeSlave-if00"
    busy_tcp = tmp_path / "tcp_busy"
    busy_tcp.write_text(
        "  sl  local_address rem_address st\n   0: 0100007F:1388 00000000:0000 0A\n",
        encoding="utf-8",
    )
    base_env = {
        **os.environ,
        "DOCKER_BIN": str(fake_docker),
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_COMPOSE_VERSION": "2.24.4",
        "SERIAL_BY_ID_DIR": str(serial_dir),
        "PROC_NET_TCP": str(empty_tcp),
        "PROC_NET_TCP6": str(empty_tcp),
    }

    # Low compose version rejected
    low = subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--non-interactive"],
        env={**base_env, "FAKE_COMPOSE_VERSION": "2.20.0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert low.returncode != 0

    # Busy port 5000 rejected
    busy = subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--non-interactive"],
        env={**base_env, "PROC_NET_TCP": str(busy_tcp)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert busy.returncode != 0

    subprocess.run(
        [str(SCRIPT), "setup", "--env-file", str(env_file), "--slave-port", str(slave), "--non-interactive"],
        check=True,
        env=base_env,
        capture_output=True,
    )

    # up without confirmation must fail
    no_confirm = subprocess.run(
        [str(SCRIPT), "up", "--env-file", str(env_file)],
        stdin=subprocess.DEVNULL,
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_confirm.returncode != 0

    # up with --confirm-safety runs config -q and builds when image missing
    docker_log.write_text("", encoding="utf-8")
    up_ok = subprocess.run(
        [str(SCRIPT), "up", "--env-file", str(env_file), "--confirm-safety"],
        env={**base_env, "FAKE_IMAGE_EXISTS": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert up_ok.returncode == 0, up_ok.stderr
    logged = docker_log.read_text(encoding="utf-8")
    assert "config -q" in logged
    assert "up -d --build" in logged

    # down must never pass -v or --volumes
    docker_log.write_text("", encoding="utf-8")
    down_ok = subprocess.run(
        [str(SCRIPT), "down", "--env-file", str(env_file)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert down_ok.returncode == 0, down_ok.stderr
    down_log = docker_log.read_text(encoding="utf-8")
    assert "down" in down_log
    assert " -v" not in down_log
    assert "--volumes" not in down_log


def test_secret_env_file_is_gitignored_and_dockerignored() -> None:
    ign = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "check-ignore", "deploy/.env.showroom"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ign.returncode == 0
    ex = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "check-ignore", "deploy/.env.showroom.example"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ex.returncode != 0
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "deploy/.env.showroom" in dockerignore
    assert ".env.*" in dockerignore
