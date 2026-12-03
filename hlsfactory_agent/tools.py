"""Vendor tool installs on the host, resolved into read-only container mounts. Nothing from a tool is
copied anywhere; a missing install resolves to None and the caller reports the step as not runnable."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MGC_HOME = "/tools/software/siemens/catapult/latest/Mgc_home"
DEFAULT_MGC_LICENSE = "1717@ece-winlic.ece.gatech.edu"
DEFAULT_VITIS_HLS = "/tools/software/xilinx/ARCHIVE/Vitis_HLS/2024.1"
DEFAULT_XILINX_LICENSE = "2100@ece-winlic.ece.gatech.edu"
DEFAULT_BAMBU_APPDIR = "/export/hdd/scratch/tshukla31/tools/bambu-2026.11"  # 2024.10 sits beside it (BAMBU_APPDIR selects)
DEFAULT_DYNAMATIC_IMAGE = "hlsfactory/dynamatic:latest"  # docker_images/build_dynamatic.sh
DYNAMATIC_ROOT = "/opt/dynamatic"  # where the image keeps the built tree (symlink in Dockerfile.dynamatic)
DEFAULT_ALTERA_HLS = "/tools/software/altera/hls/2026.1_beta"  # HLS IP Gen beta: altera_hls/aclsycl beside an `altera` Quartus link
ALTERA_HLS_MOUNT = "/altera_hls"  # where the vendor's own Apptainer image binds the install, so its fpgavars.sh paths hold
AHLS = f"{ALTERA_HLS_MOUNT}/aclsycl/bin/ahls"  # absolute: a login shell resets PATH


@dataclass(frozen=True)
class ToolInstallation:
    volumes: dict[str, dict[str, str]] = field(default_factory=dict)  # host path -> docker volume spec
    environment: dict[str, str] = field(default_factory=dict)
    image: str | None = None  # a tool that only ships as its own image (Dynamatic) runs there instead of hlsfactory-agent


def _ro(host: Path, container: str) -> dict[str, dict[str, str]]:
    return {str(host): {"bind": container, "mode": "ro"}}


def catapult_installation(mgc_home: str | Path | None = None) -> ToolInstallation | None:
    root = Path(mgc_home or os.environ.get("MGC_HOME", DEFAULT_MGC_HOME)).resolve()
    if not (root / "bin" / "catapult").is_file():
        return None
    lic = os.environ.get("SALT_LICENSE_FILE") or os.environ.get("MGLS_LICENSE_FILE") or DEFAULT_MGC_LICENSE
    return ToolInstallation(
        _ro(root, "/opt/siemens/catapult"),
        {"MGC_HOME": "/opt/siemens/catapult", "MGLS_LICENSE_FILE": lic, "SALT_LICENSE_FILE": lic},
    )


def vitis_installation(vitis_dir: str | Path | None = None, vivado_dir: str | Path | None = None) -> ToolInstallation | None:
    """Legacy layout `<root>/Vitis_HLS/<version>` with the matching `<root>/Vivado/<version>` (csynth needs its
    part database); the layout of the lab install. After hls-eval's resolver."""
    hls = Path(vitis_dir or os.environ.get("XILINX_HLS", DEFAULT_VITIS_HLS)).resolve()
    if not (hls / "bin" / "vitis_hls").is_file():
        return None
    vivado = Path(vivado_dir).resolve() if vivado_dir else hls.parent.parent / "Vivado" / hls.name
    if not (vivado / "bin" / "vivado").is_file() or not (vivado / "data" / "parts").is_dir():
        return None
    lic = os.environ.get("XILINXD_LICENSE_FILE") or DEFAULT_XILINX_LICENSE
    return ToolInstallation(
        {**_ro(hls, "/opt/amd/hls"), **_ro(vivado, "/opt/amd/vivado")},
        {"XILINX_HLS": "/opt/amd/hls", "XILINX_VIVADO": "/opt/amd/vivado", "XILINXD_LICENSE_FILE": lic,
         "PATH": "/opt/amd/hls/bin:/usr/local/bin:/usr/bin:/bin"},
    )


def bambu_installation(app_dir: str | Path | None = None) -> ToolInstallation | None:
    """An extracted Bambu AppImage (`bambu-<ver>.AppImage --appimage-extract`): AppRun puts the bundled
    clang, PandA data and soft libm on the path, so the driver calls `$BAMBU` rather than `bambu`."""
    root = Path(app_dir or os.environ.get("BAMBU_APPDIR", DEFAULT_BAMBU_APPDIR)).resolve()
    if not (root / "AppRun").is_file() or not (root / "usr" / "bin" / "bambu").is_file():
        return None
    return ToolInstallation(
        _ro(root, "/opt/panda/bambu"),
        {"APPDIR": "/opt/panda/bambu", "ARGV0": "bambu", "OWD": "/work", "BAMBU": "/opt/panda/bambu/AppRun"},
    )


def dynamatic_installation(image: str | None = None) -> ToolInstallation | None:
    """Dynamatic only ships as a from-source build, so it is built into its own image (docker_images/Dockerfile.dynamatic)
    and synthesis runs in that image rather than mounting an install into hlsfactory-agent."""
    name = image or os.environ.get("DYNAMATIC_IMAGE", DEFAULT_DYNAMATIC_IMAGE)
    try:
        import docker  # local import: the unit tests never touch a daemon

        docker.from_env().images.get(name)
    except Exception:
        return None
    return ToolInstallation({}, {"DYNAMATIC": DYNAMATIC_ROOT, "PATH": f"{DYNAMATIC_ROOT}/bin:/usr/local/bin:/usr/bin:/bin"}, image=name)


def altera_installation(root: str | Path | None = None) -> ToolInstallation | None:
    """HLS IP Gen unpacks to `altera_hls/aclsycl` (the `ahls` compiler, SYCL headers, emulation runtime) beside an
    `altera` link to a Quartus tree; both are mounted read-only where the vendor's container puts them and the
    environment is what `aclsycl/fpgavars.sh` exports. Emulation and the early-link report need no licence."""
    root = Path(root or os.environ.get("ALTERA_HLS_PATH", DEFAULT_ALTERA_HLS)).resolve()
    hls = root / "altera_hls"
    if not (hls / "aclsycl" / "bin" / "ahls").is_file():
        return None
    sdk = f"{ALTERA_HLS_MOUNT}/aclsycl"
    volumes = _ro(hls, ALTERA_HLS_MOUNT)
    if (root / "altera").is_dir():
        volumes.update(_ro((root / "altera").resolve(), "/altera"))
    return ToolInstallation(
        volumes,
        {"ALTERA_HLS_ROOT": sdk, "INTELFPGAOCLSDKROOT": sdk, "CPATH": f"{sdk}/include",
         "LD_LIBRARY_PATH": f"{sdk}/host/linux64/lib", "OCL_ICD_FILENAMES": "libintelocl_emu.so:libalteracl.so",
         "ACL_BOARD_VENDOR_PATH": "/opt/Intel/OpenCLFPGA/oneAPI/Boards",
         "PATH": f"{sdk}/bin:/usr/local/bin:/usr/bin:/bin"},
    )


RESOLVERS = {"catapult": catapult_installation, "vitis": vitis_installation, "bambu": bambu_installation,
             "dynamatic": dynamatic_installation, "altera": altera_installation}


def installation(tool: str) -> ToolInstallation | None:
    return RESOLVERS[tool]() if tool in RESOLVERS else None
