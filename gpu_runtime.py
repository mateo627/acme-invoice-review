"""Cross-platform GPU library bootstrap and truthful device resolver for llama-cpp-python.

Call ``configure_gpu_dlls()`` (or ``load_llama_cpp()``) *before* importing ``llama_cpp``
so pip-installed NVIDIA CUDA runtime libraries (Windows ``nvidia/**/bin*`` DLLs or Linux
``nvidia/**/lib*`` shared libraries) resolve without a global CUDA Toolkit.
"""
from __future__ import annotations

import ctypes
import importlib
import json
import os
from pathlib import Path
import re
import site
import sys
import sysconfig
from typing import Any, Iterable

VALID_DEVICES: tuple[str, ...] = ("auto", "cpu", "gpu", "cuda", "metal")

# ggml_backend_dev_type enum from ggml-backend.h
_GGML_DEV_GPU_TYPES = (1, 2)  # GPU, IGPU (excludes CPU=0 and BLAS/AMX ACCEL=3)
_GGML_DEV_TYPE_NAMES = {0: "CPU", 1: "GPU", 2: "IGPU", 3: "ACCEL"}

# Retain Windows os.add_dll_directory handles and Linux RTLD_GLOBAL CDLL handles.
_DLL_DIR_HANDLES: dict[str, Any] = {}
_REGISTERED_DIRS: list[str] = []
_PRELOADED_LIBS: dict[str, ctypes.CDLL] = {}


class DeviceUnavailableError(RuntimeError):
    """Raised when an explicitly requested accelerator backend is not usable."""


def _is_shared_so(path: Path) -> bool:
    return path.is_file() and (path.name.endswith(".so") or ".so." in path.name)


def _is_nvidia_dir(path: Path) -> bool:
    return any(part.lower() == "nvidia" for part in path.parts)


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
    add(Path(sys.prefix) / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages")
    if hasattr(site, "getsitepackages"):
        try:
            for sp in site.getsitepackages():
                add(sp)
        except Exception:
            pass
    for entry in sys.path:
        if entry and Path(entry).name.lower() == "site-packages":
            add(entry)
    return candidates


def discover_nvidia_dll_dirs() -> list[Path]:
    """Return existing directories containing pip-installed NVIDIA CUDA or llama_cpp libs."""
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

    is_win, is_linux = sys.platform == "win32", sys.platform.startswith("linux")
    for sp in _candidate_site_dirs():
        nvidia_root = sp / "nvidia"
        if nvidia_root.is_dir() and (is_win or is_linux):
            matches = nvidia_root.rglob("*.dll") if is_win else (p for p in nvidia_root.rglob("*.so*") if _is_shared_so(p))
            for parent in sorted({p.parent for p in matches}):
                record(parent)
        llama_lib = sp / "llama_cpp" / "lib"
        if llama_lib.is_dir():
            record(llama_lib)

    if is_win or is_linux:
        subdirs = ("bin", os.path.join("bin", "x64"), "lib") if is_win else ("lib64", "lib")
        for env_var in ("CUDA_PATH", "CUDA_HOME"):
            root = os.environ.get(env_var)
            if root:
                for sub in subdirs:
                    if (Path(root) / sub).is_dir():
                        record(Path(root) / sub)
    return found


def _linux_so_priority(path: Path) -> tuple[int, str]:
    name = path.name.lower()
    for rank, token in enumerate(("cudart", "nvrtc-builtins", "cublaslt", "cublas", "nvrtc")):
        if token in name:
            return (rank, name)
    return (5, name)


def _preload_linux_nvidia_libs(dirs: Iterable[Path]) -> None:
    """Preload pip-installed NVIDIA .so libraries with RTLD_GLOBAL for in-process dlopen."""
    rtld_global = getattr(ctypes, "RTLD_GLOBAL", 0)
    pending: list[Path] = []
    seen_real: set[str] = set()
    for directory in dirs:
        if not (_is_nvidia_dir(directory) and directory.is_dir()):
            continue
        for candidate in directory.iterdir():
            if not candidate.name.startswith(("libcudart.", "libcublas.", "libcublasLt.", "libnvrtc.", "libnvrtc-builtins.")):
                continue
            if not _is_shared_so(candidate):
                continue
            try:
                real_key = str(candidate.resolve())
            except OSError:
                continue
            if real_key not in _PRELOADED_LIBS and real_key not in seen_real:
                seen_real.add(real_key)
                pending.append(candidate)

    pending.sort(key=_linux_so_priority)
    for _ in range(2):
        if not pending:
            break
        retry, progressed = [], False
        for so_path in pending:
            try:
                _PRELOADED_LIBS[str(so_path.resolve())] = ctypes.CDLL(str(so_path), mode=rtld_global)
                progressed = True
            except OSError:
                retry.append(so_path)
        pending = retry
        if not progressed:
            break


def configure_gpu_dlls(extra_dirs: Iterable[str | os.PathLike[str]] = ()) -> list[str]:
    """Register discovered NVIDIA/llama_cpp library directories before importing ``llama_cpp``.

    - Windows: registers ``os.add_dll_directory`` (retained handles) and prepends ``PATH``
      so ``LoadLibraryExW`` with ``winmode=0`` resolves transitive CUDA DLLs.
    - Linux: prepends ``LD_LIBRARY_PATH`` (for child processes) and preloads pip-installed
      NVIDIA ``.so`` files with ``RTLD_GLOBAL`` for in-process ``dlopen`` resolution.
    - macOS: Metal uses system frameworks; returns discovered directories safely.
    """
    dirs = discover_nvidia_dll_dirs()
    seen = {os.path.normcase(str(d)) for d in dirs}
    for raw in extra_dirs:
        p = Path(raw)
        if p.is_dir():
            resolved = p.resolve()
            key = os.path.normcase(str(resolved))
            if key not in seen:
                seen.add(key)
                dirs.append(resolved)

    if sys.platform == "win32":
        existing = os.environ.get("PATH", "")
        path_keys = {os.path.normcase(p) for p in existing.split(os.pathsep) if p}
        prepend: list[str] = []
        for d in dirs:
            s, key = str(d), os.path.normcase(str(d))
            if key not in _DLL_DIR_HANDLES and hasattr(os, "add_dll_directory"):
                _DLL_DIR_HANDLES[key] = os.add_dll_directory(s)
                _REGISTERED_DIRS.append(s)
            if key not in path_keys:
                prepend.append(s)
                path_keys.add(key)
        if prepend:
            os.environ["PATH"] = os.pathsep.join(prepend + ([existing] if existing else []))
        return list(_REGISTERED_DIRS)

    if sys.platform.startswith("linux"):
        existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
        current_ld = [p for p in existing_ld.split(os.pathsep) if p] if existing_ld else []
        prepend_ld = [str(d) for d in dirs if str(d) not in set(current_ld)]
        if prepend_ld:
            os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(prepend_ld + current_ld)
        _preload_linux_nvidia_libs(dirs)

    return [str(d) for d in dirs]


def load_llama_cpp():
    """Configure GPU library paths and return the imported ``llama_cpp`` module."""
    configure_gpu_dlls()
    return importlib.import_module("llama_cpp")


def _find_llama_lib_dir(llama_cpp: Any) -> Path | None:
    if llama_cpp is None:
        return None
    for holder in (getattr(llama_cpp, "llama_cpp", None), llama_cpp):
        base = getattr(holder, "_base_path", None)
        if base:
            try:
                p = Path(base).resolve()
                if p.is_dir():
                    return p
            except OSError:
                pass
    mod_file = getattr(llama_cpp, "__file__", None)
    if mod_file:
        try:
            p = Path(mod_file).resolve().parent / "lib"
            if p.is_dir():
                return p
        except OSError:
            pass
    return None


def _has_backend_library(lib_dir: Path | None, stem: str) -> bool:
    if lib_dir is None or not lib_dir.is_dir():
        return False
    direct = (f"{stem}.dll", f"lib{stem}.dll", f"lib{stem}.so", f"lib{stem}.dylib", f"{stem}.dylib")
    return any((lib_dir / name).is_file() for name in direct) or any(
        _is_shared_so(p) for p in lib_dir.glob(f"lib{stem}.so.*")
    )


def _classify_backend_label(registry: str, device_name: str = "") -> str:
    reg, dev = registry.strip().lower(), device_name.strip().lower()
    if reg in ("rocm", "hip") or dev.startswith(("rocm", "hip")):
        return "gpu"
    if reg.startswith("cuda") or dev.startswith("cuda"):
        return "cuda"
    if reg.startswith("metal") or dev.startswith(("mtl", "metal")):
        return "metal"
    return "gpu"


def _load_ggml_handles(llama_cpp: Any) -> list[ctypes.CDLL]:
    handles: list[ctypes.CDLL] = []
    seen: set[int] = set()

    def add(lib: Any) -> None:
        if isinstance(lib, ctypes.CDLL) and getattr(lib, "_handle", None) not in seen:
            seen.add(lib._handle)
            handles.append(lib)

    add(getattr(getattr(llama_cpp, "llama_cpp", None), "_lib", None))
    add(getattr(llama_cpp, "_lib", None))
    lib_dir = _find_llama_lib_dir(llama_cpp)
    if lib_dir is None:
        return handles

    for stem in ("ggml", "ggml-base"):
        if sys.platform == "win32":
            paths = [lib_dir / f"{stem}.dll", lib_dir / f"lib{stem}.dll"]
        elif sys.platform == "darwin":
            paths = [lib_dir / f"lib{stem}.dylib", lib_dir / f"lib{stem}.so", lib_dir / f"{stem}.dylib"]
        else:
            paths = [lib_dir / f"lib{stem}.so", *sorted(lib_dir.glob(f"lib{stem}.so.*"))]
        for path in paths:
            if path.is_file():
                try:
                    add(ctypes.CDLL(str(path)))
                except OSError:
                    pass
    return handles


def _c_sym(handles: Iterable[ctypes.CDLL], name: str, argtypes: list[Any], restype: Any) -> Any | None:
    for lib in handles:
        fn = getattr(lib, name, None)
        if fn is not None:
            fn.argtypes, fn.restype = argtypes, restype
            return fn
    return None


def _decode_cstr(raw: bytes | None) -> str:
    return raw.decode("utf-8", errors="replace").strip() if raw else ""


def _enumerate_ggml_devices(llama_cpp: Any) -> tuple[bool, list[dict[str, Any]]]:
    """Query live ggml backend devices via ctypes. Returns ``(enumerated, devices)``."""
    handles = _load_ggml_handles(llama_cpp)
    if not handles:
        return False, []

    dev_count = _c_sym(handles, "ggml_backend_dev_count", [], ctypes.c_size_t)
    dev_get = _c_sym(handles, "ggml_backend_dev_get", [ctypes.c_size_t], ctypes.c_void_p)
    dev_name = _c_sym(handles, "ggml_backend_dev_name", [ctypes.c_void_p], ctypes.c_char_p)
    dev_type = _c_sym(handles, "ggml_backend_dev_type", [ctypes.c_void_p], ctypes.c_int)
    if not (dev_count and dev_get and dev_name and dev_type):
        return False, []

    dev_desc = _c_sym(handles, "ggml_backend_dev_description", [ctypes.c_void_p], ctypes.c_char_p)
    dev_reg = _c_sym(handles, "ggml_backend_dev_backend_reg", [ctypes.c_void_p], ctypes.c_void_p)
    reg_name = _c_sym(handles, "ggml_backend_reg_name", [ctypes.c_void_p], ctypes.c_char_p)

    try:
        count = int(dev_count())
        if count == 0 and callable(getattr(llama_cpp, "llama_backend_init", None)):
            llama_cpp.llama_backend_init()
            count = int(dev_count())
    except Exception:
        return False, []
    if count == 0:
        return False, []

    devices: list[dict[str, Any]] = []
    for idx in range(count):
        ptr = dev_get(idx)
        if not ptr:
            continue
        name = _decode_cstr(dev_name(ptr))
        type_id = int(dev_type(ptr))
        desc = _decode_cstr(dev_desc(ptr)) if dev_desc else ""
        reg_ptr = dev_reg(ptr) if (dev_reg and reg_name) else None
        registry = _decode_cstr(reg_name(reg_ptr)) if (reg_ptr and reg_name) else ""
        is_gpu = type_id in _GGML_DEV_GPU_TYPES
        devices.append(
            {
                "name": name,
                "description": desc,
                "type": _GGML_DEV_TYPE_NAMES.get(type_id, str(type_id)),
                "registry": registry,
                "backend": _classify_backend_label(registry, name) if is_gpu else "cpu",
                "is_gpu": is_gpu,
            }
        )
    return True, devices


def _read_system_info(llama_cpp: Any) -> str | None:
    for holder in (llama_cpp, getattr(llama_cpp, "llama_cpp", None)):
        fn = getattr(holder, "llama_print_system_info", None)
        if callable(fn):
            try:
                raw = fn()
                return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else (str(raw) if raw is not None else None)
            except Exception:
                return None
    return None


def _parse_system_info_backends(system_info: str | None) -> list[str]:
    if not system_info:
        return []
    found: list[str] = []
    if re.search(r"(?i)\b(?:ROCm|HIP)\s*(?::|=\s*1\b)", system_info):
        found.append("gpu")
    elif re.search(r"(?i)\bCUDA\s*(?::|=\s*1\b)", system_info):
        found.append("cuda")
    if re.search(r"(?i)\bMetal\s*(?::|=\s*1\b)", system_info):
        found.append("metal")
    if re.search(r"(?i)\b(?:Vulkan|SYCL|OpenCL|CLBlast|MUSA|CANN|WebGPU)\s*(?::|=\s*1\b)", system_info):
        if "gpu" not in found:
            found.append("gpu")
    return found


def _inspect_llama_runtime(llama_cpp: Any) -> dict[str, Any]:
    if llama_cpp is None:
        return {
            "offload_supported": False,
            "ggml_enumerated": False,
            "devices": [],
            "system_info": None,
            "compiled_backends": [],
            "available_backends": [],
        }

    offload_fn = getattr(llama_cpp, "llama_supports_gpu_offload", None)
    offload_supported = False
    if callable(offload_fn):
        try:
            offload_supported = bool(offload_fn())
        except Exception:
            offload_supported = False

    system_info = _read_system_info(llama_cpp)
    compiled_backends = _parse_system_info_backends(system_info)
    ggml_enumerated, devices = _enumerate_ggml_devices(llama_cpp)

    available: list[str] = []
    if offload_supported:
        candidates = (
            [d["backend"] for d in devices if d["is_gpu"]]
            if ggml_enumerated
            else (compiled_backends or ["gpu"])
        )
        for backend in candidates:
            if backend not in available:
                available.append(backend)

    return {
        "offload_supported": offload_supported,
        "ggml_enumerated": ggml_enumerated,
        "devices": devices,
        "system_info": system_info,
        "compiled_backends": compiled_backends,
        "available_backends": available,
    }


def _preferred_gpu_backend(available: list[str]) -> str | None:
    return next((b for b in ("cuda", "metal", "gpu") if b in available), None)


def _unavailable_message(requested: str, inspection: dict[str, Any], llama_cpp: Any) -> str:
    if llama_cpp is None:
        return f"Requested device '{requested}' is unavailable because llama_cpp is not loaded. Install llama-cpp-python or pass --device cpu."

    plat, avail, compiled = sys.platform, inspection["available_backends"], inspection["compiled_backends"]
    avail_str = ", ".join(avail) if avail else "none (CPU only)"

    if requested == "cuda":
        if plat == "darwin":
            alt = "--device metal or --device auto" if "metal" in avail else "--device auto or --device cpu"
            return f"CUDA is not supported on macOS (active GPU backends: {avail_str}). Use {alt}."
        if "cuda" in compiled:
            return (
                "CUDA backend is present in llama-cpp-python, but no usable NVIDIA CUDA GPU device "
                "was detected. Check your NVIDIA driver and CUDA_VISIBLE_DEVICES, or pass --device cpu / --device auto."
            )
        hint = (
            "Install a CUDA wheel (e.g. pip install -r requirements-cuda-windows.txt)"
            if plat == "win32"
            else "Install a CUDA-enabled llama-cpp-python build with NVIDIA CUDA runtime libraries"
        )
        return f"Requested device 'cuda' is unavailable (active GPU backends: {avail_str}). {hint}, or pass --device cpu / --device auto."

    if requested == "metal":
        if plat != "darwin":
            alt = f"--device {avail[0]} or --device gpu" if avail else "--device cpu or --device auto"
            return f"Metal is only available on macOS (platform: {plat}; active GPU backends: {avail_str}). Use {alt}."
        if "metal" in compiled:
            return "Metal backend is compiled in llama-cpp-python, but no usable Metal GPU device was detected. Pass --device cpu or --device auto."
        return (
            f"Requested device 'metal' is unavailable (active GPU backends: {avail_str}). "
            'Reinstall llama-cpp-python with Metal enabled (CMAKE_ARGS="-DGGML_METAL=on"), or pass --device cpu / --device auto.'
        )

    if compiled:
        return (
            f"GPU backend ({', '.join(compiled)}) is present in llama-cpp-python, but no usable GPU device "
            "was detected. Check GPU drivers and device visibility, or pass --device cpu / --device auto."
        )
    hint = (
        "Install a GPU-enabled build (for NVIDIA: pip install -r requirements-cuda-windows.txt)"
        if plat == "win32"
        else ('Install a Metal-enabled llama-cpp-python build (CMAKE_ARGS="-DGGML_METAL=on")' if plat == "darwin"
              else "Install a CUDA/Vulkan/ROCm-enabled llama-cpp-python build with working GPU drivers")
    )
    return f"No active GPU backend is available in this llama-cpp-python runtime (active GPU backends: {avail_str}). {hint}, or pass --device cpu / --device auto."


def resolve_device(llama_cpp: Any, requested: str = "auto") -> str:
    """Resolve ``requested`` ('auto', 'cpu', 'gpu', 'cuda', 'metal') against live llama_cpp.

    Returns ``'cpu'``, ``'cuda'``, ``'metal'``, or ``'gpu'`` based on actual active backend
    and hardware device availability (never library filenames alone). ``'auto'`` falls back
    to ``'cpu'``; unavailable explicit accelerators raise ``DeviceUnavailableError``
    (a ``RuntimeError`` subclass) with an actionable message.
    """
    if not isinstance(requested, str) or requested.strip().lower() not in VALID_DEVICES:
        raise ValueError(f"Unsupported device {requested!r}. Expected one of: {', '.join(VALID_DEVICES)}.")
    req = requested.strip().lower()
    if req == "cpu":
        return "cpu"

    inspection = _inspect_llama_runtime(llama_cpp)
    available = inspection["available_backends"]
    if req == "auto":
        return _preferred_gpu_backend(available) or "cpu"
    if req == "gpu":
        chosen = _preferred_gpu_backend(available)
        if chosen is not None:
            return chosen
        raise DeviceUnavailableError(_unavailable_message(req, inspection, llama_cpp))
    if req in available:
        return req
    raise DeviceUnavailableError(_unavailable_message(req, inspection, llama_cpp))


def probe_gpu_runtime() -> dict[str, Any]:
    """Configure library paths, import ``llama_cpp``, and report GPU offload readiness."""
    dll_dirs = configure_gpu_dlls()
    nvidia_dlls: list[str] = []
    for d in dll_dirs:
        p = Path(d)
        if _is_nvidia_dir(p) and p.is_dir():
            if sys.platform == "win32":
                nvidia_dlls.extend(sorted(f.name for f in p.glob("*.dll")))
            elif sys.platform.startswith("linux"):
                nvidia_dlls.extend(sorted(f.name for f in p.iterdir() if _is_shared_so(f)))

    info: dict[str, Any] = {
        "python": sys.executable,
        "platform": sys.platform,
        "dll_dirs": dll_dirs,
        "nvidia_dlls": nvidia_dlls,
        "llama_cpp_version": None,
        "llama_cpp_lib_dir": None,
        "has_ggml_cuda": False,
        "has_ggml_vulkan": False,
        "has_ggml_metal": False,
        "gpu_offload_supported": False,
        "available_backends": [],
        "active_devices": [],
        "resolved_auto_device": "cpu",
        "recommended_n_gpu_layers": 0,
        "system_info": None,
        "error": None,
    }
    try:
        llama_cpp = importlib.import_module("llama_cpp")
        lib_dir = _find_llama_lib_dir(llama_cpp)
        inspection = _inspect_llama_runtime(llama_cpp)
        resolved_auto = _preferred_gpu_backend(inspection["available_backends"]) or "cpu"
        supported = bool(inspection["offload_supported"] and resolved_auto != "cpu")
        info.update(
            {
                "llama_cpp_version": getattr(llama_cpp, "__version__", None),
                "llama_cpp_lib_dir": str(lib_dir) if lib_dir else None,
                "has_ggml_cuda": _has_backend_library(lib_dir, "ggml-cuda"),
                "has_ggml_vulkan": _has_backend_library(lib_dir, "ggml-vulkan"),
                "has_ggml_metal": _has_backend_library(lib_dir, "ggml-metal"),
                "gpu_offload_supported": supported,
                "available_backends": inspection["available_backends"],
                "active_devices": [{k: v for k, v in dev.items() if k != "is_gpu"} for dev in inspection["devices"]],
                "resolved_auto_device": resolved_auto,
                "recommended_n_gpu_layers": -1 if supported else 0,
                "system_info": inspection["system_info"],
            }
        )
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


if __name__ == "__main__":
    print(json.dumps(probe_gpu_runtime(), indent=2))
