"""Tests de `ares setup` / `ares doctor`: detección, modelo y dry-run."""

from __future__ import annotations

from pathlib import Path

from ares.agentloop.setup import (
    Distro,
    Hardware,
    SetupOptions,
    distro_from_os_release,
    format_doctor,
    parse_env_file,
    parse_meminfo,
    parse_nvidia_smi,
    parse_os_release,
    parse_rocm_smi,
    run_doctor,
    run_setup,
    select_model,
    write_user_config,
)


def _hardware(ram_gb: float, vram_gb: float | None = None) -> Hardware:
    return Hardware(
        ram_gb=ram_gb,
        cpu_count=8,
        cpu_model="CPU de prueba",
        disk_free_gb=100.0,
        gpu_name="GPU de prueba" if vram_gb else None,
        vram_gb=vram_gb,
    )


def _distro() -> Distro:
    return distro_from_os_release(
        parse_os_release('ID=debian\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nVERSION_ID="13"\n')
    )


class FakeProbe:
    def __init__(
        self,
        *,
        version: str | None = "0.0.0",
        models: tuple[str, ...] = (),
        caps: tuple[str, ...] | None = ("completion", "tools"),
        tool_ok: bool = True,
    ) -> None:
        self._version = version
        self._models = models
        self._caps = caps
        self._tool_ok = tool_ok

    def version(self) -> str | None:
        return self._version

    def installed_models(self) -> tuple[str, ...] | None:
        return self._models if self._version else None

    def capabilities(self, model: str) -> tuple[str, ...] | None:
        return self._caps

    def tool_call_test(self, model: str) -> bool:
        return self._tool_ok


# ------------------------------------------------------------------ detección


def test_distro_debian13_y_ubuntu_lts_soportadas() -> None:
    assert _distro().supported
    ubuntu = distro_from_os_release(
        parse_os_release('ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\nVERSION_ID="24.04"\n')
    )
    assert ubuntu.supported
    vieja = distro_from_os_release(
        parse_os_release('ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\nVERSION_ID="22.04"\n')
    )
    assert not vieja.supported
    arch = distro_from_os_release(parse_os_release("ID=arch\nPRETTY_NAME=Arch\n"))
    assert not arch.supported


def test_parse_meminfo_y_gpu() -> None:
    assert abs(parse_meminfo("MemTotal:       16384000 kB\n") - 15.625) < 0.01
    assert parse_nvidia_smi("NVIDIA RTX 4060, 8188\n") == ("NVIDIA RTX 4060", 8188 / 1024)
    assert parse_nvidia_smi("sin gpu") is None
    rocm = parse_rocm_smi("Card series: RX 7800\nVRAM Total Memory (B): 17163091968\n")
    assert rocm is not None and rocm[0] == "RX 7800" and rocm[1] > 15


def test_seleccion_de_modelo_por_hardware() -> None:
    assert select_model(_hardware(32)).model == "qwen3:8b"
    assert select_model(_hardware(16)).model == "qwen3:8b"
    assert select_model(_hardware(8, vram_gb=12)).model == "qwen3:8b"
    ligero = select_model(_hardware(12))
    assert ligero.model == "qwen3:4b" and not ligero.read_only
    assert select_model(_hardware(8)).model == "qwen3:4b"
    minimo = select_model(_hardware(4))
    assert minimo.read_only and minimo.model == "qwen3:1.7b"


# --------------------------------------------------------------------- doctor


def test_doctor_todo_ok(tmp_path: Path) -> None:
    report = run_doctor(
        distro=_distro(),
        hardware=_hardware(16),
        probe=FakeProbe(models=("qwen3:8b",)),
        ollama_binary="/usr/bin/ollama",
        broker_socket=tmp_path,  # existe: simula socket activo
        env={"XDG_CONFIG_HOME": str(tmp_path)},
    )
    # La config aún no existe (warn), pero nada debe fallar.
    assert report.ok
    assert "ARES doctor" in format_doctor(report)


def test_doctor_sin_ollama_falla_con_guia(tmp_path: Path) -> None:
    report = run_doctor(
        distro=_distro(),
        hardware=_hardware(16),
        probe=FakeProbe(version=None),
        ollama_binary="",
        broker_socket=tmp_path / "no.sock",
        env={"XDG_CONFIG_HOME": str(tmp_path)},
    )
    assert not report.ok
    texto = format_doctor(report)
    assert "ares setup" in texto


# ---------------------------------------------------------------------- setup


def test_setup_dry_run_no_muta(tmp_path: Path) -> None:
    lines: list[str] = []
    calls: list[list[str]] = []
    code = run_setup(
        SetupOptions(dry_run=True),
        distro=_distro(),
        hardware=_hardware(16),
        probe=FakeProbe(models=()),
        runner=lambda argv: calls.append(argv) or 0,
        confirm=lambda _q: True,
        out=lines.append,
        env={"XDG_CONFIG_HOME": str(tmp_path)},
        broker_socket=tmp_path / "no.sock",
    )
    assert code == 0
    assert calls == []
    assert not (tmp_path / "ares" / "config.env").exists()
    assert any("qwen3:8b" in line for line in lines)
    assert any("dry-run" in line for line in lines)


def test_setup_completo_con_yes(tmp_path: Path) -> None:
    lines: list[str] = []
    calls: list[list[str]] = []
    probe = FakeProbe(models=())  # el modelo falta: debe descargarlo

    def runner(argv: list[str]) -> int:
        calls.append(argv)
        return 0

    code = run_setup(
        SetupOptions(yes=True, skip_broker=True),
        distro=_distro(),
        hardware=_hardware(12),
        probe=probe,
        runner=runner,
        confirm=lambda _q: False,  # --yes manda: no debe preguntar
        out=lines.append,
        env={"XDG_CONFIG_HOME": str(tmp_path)},
        broker_socket=tmp_path / "no.sock",
    )
    assert code == 0
    assert any("pull" in argv and "qwen3:4b" in argv for argv in calls)
    config = parse_env_file((tmp_path / "ares" / "config.env").read_text())
    assert config["ARES_AI_MODEL"] == "qwen3:4b"
    assert config["ARES_AGENT_MODE"] == "assisted"
    assert any("ares-agent chat" in line for line in lines)


def test_setup_sin_confirmacion_no_descarga(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    code = run_setup(
        SetupOptions(),
        distro=_distro(),
        hardware=_hardware(16),
        probe=FakeProbe(models=()),
        runner=lambda argv: calls.append(argv) or 0,
        confirm=lambda _q: False,
        out=lambda _line: None,
        env={"XDG_CONFIG_HOME": str(tmp_path)},
        broker_socket=tmp_path / "no.sock",
    )
    assert code == 1
    assert calls == []


def test_setup_modelo_sin_tools_se_rechaza(tmp_path: Path) -> None:
    code = run_setup(
        SetupOptions(yes=True, skip_broker=True),
        distro=_distro(),
        hardware=_hardware(16),
        probe=FakeProbe(models=("qwen3:8b",), caps=("completion",)),
        runner=lambda _argv: 0,
        confirm=lambda _q: True,
        out=lambda _line: None,
        env={"XDG_CONFIG_HOME": str(tmp_path)},
        broker_socket=tmp_path / "no.sock",
    )
    assert code == 1


def test_config_solo_lectura_en_equipo_ligero(tmp_path: Path) -> None:
    choice = select_model(_hardware(4))
    path = write_user_config(choice, env={"XDG_CONFIG_HOME": str(tmp_path)})
    config = parse_env_file(path.read_text())
    assert config["ARES_AGENT_MODE"] == "observe"


def test_firstboot_offline_usa_modelo_precargado(tmp_path: Path) -> None:
    from ares.agentloop.setup import firstboot_config

    lines: list[str] = []
    code = firstboot_config(
        hardware=_hardware(32),  # daría para 8b, pero la USB trae 4b
        probe=FakeProbe(models=("qwen3:4b",)),
        env={"XDG_CONFIG_HOME": str(tmp_path)},
        out=lines.append,
    )
    assert code == 0
    config = parse_env_file((tmp_path / "ares" / "config.env").read_text())
    assert config["ARES_AI_MODEL"] == "qwen3:4b"
    assert any("qwen3:8b" in line for line in lines)
