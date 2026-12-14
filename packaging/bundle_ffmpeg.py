#!/usr/bin/env python3
"""Relocate Apple Silicon macOS ffmpeg/ffprobe and all non-system dylibs into a standalone bundle.

Layout produced under ``<out_dir>``:
    <out_dir>/
      bin/
        ffmpeg
        ffprobe
      lib/
        *.dylib

Every binary in ``bin/`` links non-system libraries via ``@loader_path/../lib/<name>``,
every ``lib/*.dylib`` has ``LC_ID_DYLIB`` set to ``@loader_path/<name>`` and links peer
non-system libraries via ``@loader_path/<name>``, and every Mach-O file is ad-hoc signed.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from collections import deque
from pathlib import Path

SYSTEM_PREFIXES: tuple[str, ...] = (
    "/System/Library/",
    "/usr/lib/",
)
FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "/opt/homebrew",
    "/usr/local",
)

_OTOOL_DEP_RE = re.compile(r"^\s+(\S+)\s+\(compatibility version ")
_RPATH_PATH_RE = re.compile(r"^\s+path\s+(.+?)\s+\(offset\s+\d+\)\s*$")


def _run(
    cmd: list[str],
    *,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={result.returncode}): {' '.join(cmd)}\n"
            f"stdout: {result.stdout.strip()}\n"
            f"stderr: {result.stderr.strip()}"
        )
    return result


def is_system_library(dep_path: str) -> bool:
    return dep_path.startswith(SYSTEM_PREFIXES)


def get_dylib_id(macho_path: Path) -> str | None:
    """Return the LC_ID_DYLIB install name for a dylib, or None for executables."""
    res = _run(["otool", "-D", str(macho_path)])
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if len(lines) >= 2:
        return lines[1]
    return None


def get_dependencies(macho_path: Path) -> list[str]:
    """Return all shared library dependency paths reported by ``otool -L`` (excluding self ID)."""
    res = _run(["otool", "-L", str(macho_path)])
    own_id = get_dylib_id(macho_path)
    deps: list[str] = []
    for idx, line in enumerate(res.stdout.splitlines()):
        if idx == 0:
            continue
        match = _OTOOL_DEP_RE.match(line)
        if not match:
            continue
        dep = match.group(1)
        if own_id is not None and dep == own_id:
            continue
        deps.append(dep)
    return deps


def get_rpaths(macho_path: Path) -> list[str]:
    """Return all ``LC_RPATH`` entries from ``otool -l``."""
    res = _run(["otool", "-l", str(macho_path)])
    rpaths: list[str] = []
    lines = res.stdout.splitlines()
    for i, line in enumerate(lines):
        if "cmd LC_RPATH" in line:
            for follow in lines[i + 1 : i + 6]:
                match = _RPATH_PATH_RE.match(follow)
                if match:
                    rpaths.append(match.group(1))
                    break
    return rpaths


def _expand_token_path(raw: str, *, loader_dir: Path, executable_dir: Path) -> Path:
    if raw.startswith("@loader_path/"):
        return loader_dir / raw.removeprefix("@loader_path/")
    if raw == "@loader_path":
        return loader_dir
    if raw.startswith("@executable_path/"):
        return executable_dir / raw.removeprefix("@executable_path/")
    if raw == "@executable_path":
        return executable_dir
    return Path(raw)


def resolve_dependency_path(
    dep: str,
    *,
    source_macho: Path,
    source_rpaths: list[str],
    executable_dir: Path,
) -> Path:
    """Resolve a Mach-O dependency reference to an existing file on disk."""
    loader_dirs: list[Path] = []
    for d in (source_macho.parent, source_macho.resolve().parent):
        if d not in loader_dirs:
            loader_dirs.append(d)

    candidates: list[Path] = []
    if dep.startswith("@loader_path/"):
        rel = dep.removeprefix("@loader_path/")
        candidates.extend(d / rel for d in loader_dirs)
    elif dep.startswith("@executable_path/"):
        rel = dep.removeprefix("@executable_path/")
        candidates.append(executable_dir / rel)
        candidates.append(executable_dir.resolve() / rel)
    elif dep.startswith("@rpath/"):
        rel = dep.removeprefix("@rpath/")
        for rp in source_rpaths:
            for ld in loader_dirs:
                candidates.append(
                    _expand_token_path(rp, loader_dir=ld, executable_dir=executable_dir) / rel
                )
        for ld in loader_dirs:
            candidates.append(ld / rel)
        candidates.append(Path("/opt/homebrew/lib") / rel)
        candidates.append(Path("/usr/local/lib") / rel)
    else:
        candidates.append(Path(dep))

    for candidate in candidates:
        if candidate.exists():
            return candidate

    # Last-resort search under Homebrew opt/lib for @rpath libs
    basename = Path(dep).name
    for root in (Path("/opt/homebrew/opt"), Path("/opt/homebrew/lib"), Path("/usr/local/lib")):
        if not root.is_dir():
            continue
        direct = root / basename
        if direct.exists():
            return direct
        if root.name == "opt":
            for match in root.glob(f"*/lib/{basename}"):
                if match.exists():
                    return match

    raise FileNotFoundError(
        f"Cannot resolve dylib {dep!r} referenced by {source_macho} "
        f"(rpaths={source_rpaths})"
    )


def _ensure_writable(path: Path, *, executable: bool) -> None:
    mode = path.stat().st_mode
    new_mode = mode | stat.S_IWUSR | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
    if executable:
        new_mode |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    path.chmod(new_mode)


def _strip_forbidden_rpaths(macho_path: Path) -> None:
    for rpath in get_rpaths(macho_path):
        if any(prefix in rpath for prefix in FORBIDDEN_PREFIXES):
            _run(["install_name_tool", "-delete_rpath", rpath, str(macho_path)], check=False)


def _codesign_adhoc(macho_path: Path) -> None:
    _run(["codesign", "--force", "--sign", "-", str(macho_path)])


def find_system_tool(name: str, explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Specified {name} not found: {path}")
        return path
    found = shutil.which(name)
    if found:
        return Path(found)
    for fallback in (Path("/opt/homebrew/bin") / name, Path("/usr/local/bin") / name):
        if fallback.is_file():
            return fallback
    raise FileNotFoundError(f"Could not find {name} on PATH or in Homebrew")


def verify_bundle(out_dir: Path) -> dict[str, int]:
    """Verify zero Homebrew/usr-local references and runnable bundled ffmpeg/ffprobe."""
    bin_dir = out_dir / "bin"
    lib_dir = out_dir / "lib"

    macho_files: list[Path] = [
        bin_dir / "ffmpeg",
        bin_dir / "ffprobe",
        *sorted(lib_dir.glob("*.dylib")),
    ]
    if not (bin_dir / "ffmpeg").is_file() or not (bin_dir / "ffprobe").is_file():
        raise RuntimeError("Bundled ffmpeg or ffprobe missing in bin/")

    violations: list[str] = []
    for macho in macho_files:
        res = _run(["otool", "-L", str(macho)])
        for idx, line in enumerate(res.stdout.splitlines()):
            if idx == 0:
                continue
            match = _OTOOL_DEP_RE.match(line)
            if not match:
                continue
            dep = match.group(1)
            if any(dep.startswith(prefix) or prefix in dep for prefix in FORBIDDEN_PREFIXES):
                violations.append(f"{macho.name} -> {dep} (forbidden system-external path)")
                continue
            if is_system_library(dep):
                continue
            if not dep.startswith("@loader_path/"):
                violations.append(f"{macho.name} -> {dep} (not @loader_path-relative)")
                continue
            target = (macho.parent / dep.removeprefix("@loader_path/")).resolve()
            if not target.is_file():
                violations.append(f"{macho.name} -> {dep} (missing target {target})")

        for rp in get_rpaths(macho):
            if any(prefix in rp for prefix in FORBIDDEN_PREFIXES):
                violations.append(f"{macho.name} -> LC_RPATH {rp} (forbidden rpath)")

    if violations:
        details = "\n  - ".join(violations)
        raise RuntimeError(f"FFmpeg bundle relocation self-check FAILED:\n  - {details}")

    # Run bundled ffmpeg & ffprobe with clean DYLD environment
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("DYLD_")
    }
    for tool in ("ffmpeg", "ffprobe"):
        tool_path = bin_dir / tool
        res = _run([str(tool_path), "-version"], env=clean_env)
        first_line = res.stdout.splitlines()[0] if res.stdout.splitlines() else ""
        print(f"[bundle_ffmpeg] verified {tool}: {first_line}")

    return {
        "bins": 2,
        "dylibs": len(list(lib_dir.glob("*.dylib"))),
    }


def bundle_ffmpeg(
    out_dir: Path,
    *,
    ffmpeg_src: Path | None = None,
    ffprobe_src: Path | None = None,
) -> dict[str, int]:
    """Copy ffmpeg/ffprobe + recursive dylibs, rewrite install names, sign, and verify."""
    src_ffmpeg = find_system_tool("ffmpeg", str(ffmpeg_src) if ffmpeg_src else None)
    src_ffprobe = find_system_tool("ffprobe", str(ffprobe_src) if ffprobe_src else None)

    out_dir = out_dir.expanduser().resolve()
    bin_dir = out_dir / "bin"
    lib_dir = out_dir / "lib"

    if out_dir.exists():
        shutil.rmtree(out_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)

    dst_ffmpeg = bin_dir / "ffmpeg"
    dst_ffprobe = bin_dir / "ffprobe"
    shutil.copy2(src_ffmpeg.resolve(), dst_ffmpeg)
    shutil.copy2(src_ffprobe.resolve(), dst_ffprobe)
    _ensure_writable(dst_ffmpeg, executable=True)
    _ensure_writable(dst_ffprobe, executable=True)

    executable_dir = src_ffmpeg.parent

    # Queue items: (source_path_for_resolution, bundled_target_path, is_executable)
    queue: deque[tuple[Path, Path, bool]] = deque(
        [
            (src_ffmpeg, dst_ffmpeg, True),
            (src_ffprobe, dst_ffprobe, True),
        ]
    )

    # Track collected dylibs by basename -> resolved source path
    collected_dylibs: dict[str, Path] = {}
    # Track pending rewrites: bundled_target_path -> list of (old_dep, new_dep)
    rewrites: dict[Path, list[tuple[str, str]]] = {}
    processed_targets: set[Path] = set()

    while queue:
        src_path, dst_path, is_exe = queue.popleft()
        if dst_path in processed_targets:
            continue
        processed_targets.add(dst_path)

        deps = get_dependencies(src_path)
        src_rpaths = get_rpaths(src_path)
        file_rewrites: list[tuple[str, str]] = []

        for dep in deps:
            if is_system_library(dep):
                continue
            dep_basename = Path(dep).name
            resolved_dep = resolve_dependency_path(
                dep,
                source_macho=src_path,
                source_rpaths=src_rpaths,
                executable_dir=executable_dir,
            )

            target_lib = lib_dir / dep_basename
            if dep_basename not in collected_dylibs:
                collected_dylibs[dep_basename] = resolved_dep
                shutil.copy2(resolved_dep.resolve(), target_lib)
                _ensure_writable(target_lib, executable=True)
                queue.append((resolved_dep, target_lib, False))

            new_ref = (
                f"@loader_path/../lib/{dep_basename}"
                if is_exe
                else f"@loader_path/{dep_basename}"
            )
            if dep != new_ref:
                file_rewrites.append((dep, new_ref))

        rewrites[dst_path] = file_rewrites

    # Apply install_name_tool mutations and re-sign
    for dst_exe in (dst_ffmpeg, dst_ffprobe):
        _strip_forbidden_rpaths(dst_exe)
        for old_dep, new_dep in rewrites.get(dst_exe, []):
            _run(["install_name_tool", "-change", old_dep, new_dep, str(dst_exe)])
        _codesign_adhoc(dst_exe)

    for dylib_name in sorted(collected_dylibs):
        target_lib = lib_dir / dylib_name
        _strip_forbidden_rpaths(target_lib)
        _run(["install_name_tool", "-id", f"@loader_path/{dylib_name}", str(target_lib)])
        for old_dep, new_dep in rewrites.get(target_lib, []):
            _run(["install_name_tool", "-change", old_dep, new_dep, str(target_lib)])
        _codesign_adhoc(target_lib)

    stats = verify_bundle(out_dir)
    print(
        f"[bundle_ffmpeg] OK: bundled {stats['bins']} binaries + "
        f"{stats['dylibs']} dylibs into {out_dir}"
    )
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bundle standalone Apple Silicon ffmpeg & ffprobe with relocated dylibs."
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Output bundle directory (will contain bin/ and lib/).",
    )
    parser.add_argument("--ffmpeg", type=Path, default=None, help="Explicit ffmpeg binary path.")
    parser.add_argument("--ffprobe", type=Path, default=None, help="Explicit ffprobe binary path.")
    args = parser.parse_args(argv)
    bundle_ffmpeg(args.out, ffmpeg_src=args.ffmpeg, ffprobe_src=args.ffprobe)
    return 0


if __name__ == "__main__":
    sys.exit(main())
