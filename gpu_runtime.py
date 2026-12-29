"""Windows/cross-platform DLL discovery and GPU offload bootstrap for llama-cpp-python.

Call ``configure_gpu_dlls()`` (or ``load_llama_cpp()``) *before* importing ``llama_cpp``
so pip-installed NVIDIA CUDA runtime DLLs (both CUDA 13 ``nvidia/cu13/bin/x86_64`` and
CUDA 12 ``nvidia/<pkg>/bin`` layouts) are discoverable without a global CUDA Toolkit.
"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import site
import sys
import sysconfig
from typing import Any, Iterable

# Retain os.add_dll_directory handles for the lifetime of the process; if garbage-collected,
# Windows removes the registered DLL search directory.
_DLL_DIR_HANDLES: dict[str, Any] = {}
_REGISTERED_DIRS: list[str] = []


def _candidate_site_dirs() -> list[Path]:
    candidates: list[Path] = []
    seen: set[str] = set()

    def add(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            p = Path(raw).resolve()
        except OSError:
            return
        key = os.path.normcase(str(p))
        if key not in seen and p.is_dir():
            seen.add(key)
            candidates.append(p)

    # Prefer active interpreter's site-packages first so .gpu never pulls from another env.
    for key in ("platlib", "purelib"):
        add(sysconfig.get_paths().get(key))
    add(Path(sys.prefix) / "Lib" / "site-packages")
    if hasattr(site, "getsitepackages"):
        try:
            for sp in site.getsitepackages():
                add(sp)
        except Exception:
            pass
    for entry in sys.path:
        if entry:
            p = Path(entry)
            if p.name.lower() == "site-packages":
                add(p)
    return candidates


def discover_nvidia_dll_dirs() -> list[Path]:
    """Return existing directories containing pip-installed NVIDIA CUDA or llama_cpp DLLs."""
    found: list[Path] = []
    seen: set[str] = set()

    def record(directory: Path) -> None:
        try:
            resolved = directory.resolve()
        except OSError:
            return
        key = os.path.normcase(str(resolved))
        if key not in seen and resolved.is_dir():
            seen.add(key)
            found.append(resolved)

    for sp in _candidate_site_dirs():
        nvidia_root = sp / "nvidia"
        if nvidia_root.is_dir():
            # Covers CUDA 13 (nvidia/cu13/bin/x86_64) and CUDA 12 (nvidia/<pkg>/bin).
            dll_parents: set[Path] = set()
            for dll in nvidia_root.rglob("*.dll"):
                dll_parents.add(dll.parent)
            for parent in sorted(dll_parents):
                record(parent)

        llama_lib = sp / "llama_cpp" / "lib"
        if llama_lib.is_dir():
            record(llama_lib)

    # Optional fallback if a local toolkit env var is already set.
    for env_var in ("CUDA_PATH", "CUDA_HOME"):
        root = os.environ.get(env_var)
        if root:
            for sub in ("bin", os.path.join("bin", "x64"), "lib"):
                candidate = Path(root) / sub
                if candidate.is_dir():
                    record(candidate)

    return found


def configure_gpu_dlls(extra_dirs: Iterable[str | os.PathLike[str]] = ()) -> list[str]:
    """Register discovered NVIDIA/llama_cpp DLL directories before importing ``llama_cpp``.

    On Windows, ``llama_cpp._ctypes_extensions.load_shared_library`` passes
    ``winmode=ctypes.RTLD_GLOBAL`` (which is ``0`` on Windows), causing ``LoadLibraryExW``
    to consult ``PATH`` rather than only ``AddDllDirectory`` entries. Registering both
    ``os.add_dll_directory`` (with retained handles) and prepending to ``PATH`` ensures
    transitive CUDA dependencies (e.g. ``cublas64_13.dll``, ``cublasLt64_13.dll``) resolve
    in clean subprocesses without global installs.
    """
    dirs: list[Path] = discover_nvidia_dll_dirs()
    for raw in extra_dirs:
        p = Path(raw)
        if p.is_dir():
            dirs.append(p.resolve())

    if sys.platform != "win32":
        return [str(d) for d in dirs]

    current_path_entries = os.environ.get("PATH", "").split(os.pathsep) if os.environ.get("PATH") else []
    path_keys = {os.path.normcase(p) for p in current_path_entries if p}
    prepend: list[str] = []

    for d in dirs:
        s = str(d)
        key = os.path.normcase(s)
        if key not in _DLL_DIR_HANDLES and hasattr(os, "add_dll_directory"):
            _DLL_DIR_HANDLES[key] = os.add_dll_directory(s)
            _REGISTERED_DIRS.append(s)
        if key not in path_keys:
            prepend.append(s)
            path_keys.add(key)

    if prepend:
        existing = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join(prepend + ([existing] if existing else []))

    return list(_REGISTERED_DIRS)


def load_llama_cpp():
    """Configure Windows GPU DLL paths and return the imported ``llama_cpp`` module."""
    configure_gpu_dlls()
    return importlib.import_module("llama_cpp")


def probe_gpu_runtime() -> dict[str, Any]:
    """Configure DLL paths, import ``llama_cpp``, and report GPU offload readiness."""
    dll_dirs = configure_gpu_dlls()
    nvidia_dlls: list[str] = []
    for d in dll_dirs:
        p = Path(d)
        if "nvidia" in [part.lower() for part in p.parts]:
            nvidia_dlls.extend(sorted(f.name for f in p.glob("*.dll")))

    info: dict[str, Any] = {
        "python": sys.executable,
        "platform": sys.platform,
        "dll_dirs": dll_dirs,
        "nvidia_dlls": nvidia_dlls,
        "llama_cpp_version": None,
        "llama_cpp_lib_dir": None,
        "has_ggml_cuda": False,
        "has_ggml_vulkan": False,
        "gpu_offload_supported": False,
        "recommended_n_gpu_layers": 0,
        "error": None,
    }
    try:
        llama_cpp = importlib.import_module("llama_cpp")
        lib_dir = Path(llama_cpp.__file__).resolve().parent / "lib"
        supported = bool(llama_cpp.llama_supports_gpu_offload())
        info.update(
            {
                "llama_cpp_version": getattr(llama_cpp, "__version__", None),
                "llama_cpp_lib_dir": str(lib_dir),
                "has_ggml_cuda": (lib_dir / "ggml-cuda.dll").is_file(),
                "has_ggml_vulkan": (lib_dir / "ggml-vulkan.dll").is_file(),
                "gpu_offload_supported": supported,
                "recommended_n_gpu_layers": -1 if supported else 0,
            }
        )
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


if __name__ == "__main__":
    print(json.dumps(probe_gpu_runtime(), indent=2))
