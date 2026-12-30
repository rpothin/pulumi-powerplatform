"""Build and verify release artifacts for the Power Platform provider.

Subcommands:
  build-provider   Build a self-contained provider plugin archive for one target.
  verify-native    Check that every native binary in a plugin directory matches the target.
  inspect          Fail if packages contain local config, test data, or tenant identifiers.
  manifest         Write a checksum manifest for a directory of release artifacts.
  verify-manifest  Verify a directory against a checksum manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_NAME = "powerplatform"
PLUGIN_DIR_NAME = f"pulumi-resource-{PROVIDER_NAME}"
PACKAGE_NAME = "rpothin_powerplatform"
DEV_VERSION = "0.0.0"

TARGETS = {
    ("linux", "amd64"): ("elf", 62),
    ("linux", "arm64"): ("elf", 183),
    ("darwin", "amd64"): ("macho", 0x01000007),
    ("darwin", "arm64"): ("macho", 0x0100000C),
    ("windows", "amd64"): ("pe", 0x8664),
}

# pymsalruntime (required via azure-identity-broker -> msal[broker]) publishes no
# Linux ARM64 wheels. The provider never uses brokered auth, and msal/azure-identity
# treat a missing pymsalruntime as "broker unavailable", so these targets ship
# without it.
BROKERLESS_TARGETS = {("linux", "arm64")}
BROKER_STUB_VERSION = "0.20.999+brokerless"

# Vendored debugger helpers intentionally ship binaries for several architectures.
MULTI_ARCH_ALLOWLIST = ("debugpy/_vendored/",)

NATIVE_SUFFIXES = (".so", ".pyd", ".dylib", ".dll")

MAIN_PY = (
    '"""Plugin entry point for Pulumi Python language host."""\n'
    f"from {PACKAGE_NAME}.__main__ import main\n\n"
    'if __name__ == "__main__":\n'
    "    main()\n"
)
VENV_SHIM = (
    "#!/usr/bin/env bash\n"
    "# Pulumi puts this directory first on PATH; skip it so python3 doesn't resolve to this shim.\n"
    'SELF_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
    'PLUGIN_DIR="$(cd "$SELF_DIR/../.." && pwd)"\n'
    "PYTHON=\"$(PATH=\"$(printf '%s' \"$PATH\" | tr ':' '\\n' | grep -vxF \"$SELF_DIR\" | paste -sd: -)\" "
    'command -v python3)"\n'
    'if [ -z "$PYTHON" ]; then echo "python3 not found on PATH" >&2; exit 127; fi\n'
    'PYTHONPATH="$PLUGIN_DIR${PYTHONPATH:+:$PYTHONPATH}" exec "$PYTHON" "$@"\n'
)
WRAPPER = (
    "#!/usr/bin/env bash\n"
    'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
    f'PYTHONPATH="$SCRIPT_DIR${{PYTHONPATH:+:$PYTHONPATH}}" exec python -m {PACKAGE_NAME} "$@"\n'
)
WINDOWS_WRAPPER = (
    f"@echo off\r\nset SCRIPT_DIR=%~dp0\r\nset PYTHONPATH=%SCRIPT_DIR%;%PYTHONPATH%\r\npython -m {PACKAGE_NAME} %*\r\n"
)
EXECUTABLES = {"venv/bin/python3", "venv/bin/python", PLUGIN_DIR_NAME}

FORBIDDEN_PATH = re.compile(
    r"(^|/)(\.env(\.[^/]*)?|Pulumi\.[^/]+\.ya?ml|\.pulumi|tests?|fixtures?|__snapshots__)(/|$)",
    re.IGNORECASE,
)
GUID = re.compile(rb"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
TENANT_HOST = re.compile(rb"\b([a-z0-9-]+)\.(crm[0-9]*\.dynamics\.com|onmicrosoft\.com)\b", re.IGNORECASE)
ALLOWED_GUIDS = {
    b"00000000-0000-0000-0000-000000000000",
    # Pulumi's public sentinel for unknown values (pulumi.runtime.rpc.UNKNOWN).
    b"04da6b54-80e4-46f7-96ec-b56ff0331ba9",
}
ALLOWED_HOST_LABELS = {b"org123", b"contoso", b"yourorg", b"example"}


def normalize_version(version: str) -> str:
    version = version.removeprefix("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"Version '{version}' must look like X.Y.Z or vX.Y.Z")
    return version


def substitute_version(path: Path, version: str) -> None:
    text = path.read_text(encoding="utf-8")
    if DEV_VERSION not in text:
        raise SystemExit(f"{path} does not contain the development version {DEV_VERSION}")
    path.write_text(text.replace(DEV_VERSION, version), encoding="utf-8")


def write_broker_stub(directory: Path) -> Path:
    """Write an empty pymsalruntime wheel so pip can resolve msal[broker] without it."""
    dist_info = f"pymsalruntime-{BROKER_STUB_VERSION}.dist-info"
    files = {
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: pymsalruntime\nVersion: {BROKER_STUB_VERSION}\n",
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: release-artifacts\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{dist_info}/top_level.txt": "",
    }
    record = "".join(f"{path},,\n" for path in files) + f"{dist_info}/RECORD,,\n"
    files[f"{dist_info}/RECORD"] = record
    wheel = directory / f"pymsalruntime-{BROKER_STUB_VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return wheel


def remove_broker_runtime(plugin_dir: Path) -> None:
    removed = False
    for path in plugin_dir.glob("pymsalruntime*"):
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        removed = True
    if not removed:
        raise SystemExit("Expected the pymsalruntime placeholder in the plugin directory")


def binary_identity(data: bytes) -> tuple[str, set[int]] | None:
    """Return the binary format and machine types for a native file header."""
    if data[:4] == b"\x7fELF" and len(data) >= 20:
        order = "<" if data[5] == 1 else ">"
        return "elf", {struct.unpack_from(f"{order}H", data, 18)[0]}
    if data[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe") and len(data) >= 8:
        return "macho", {struct.unpack_from("<i", data, 4)[0] & 0xFFFFFFFF}
    if data[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") and len(data) >= 8:
        count = struct.unpack_from(">I", data, 4)[0]
        size = 20 if data[3] == 0xBE else 32
        cpus = {
            struct.unpack_from(">I", data, 8 + index * size)[0]
            for index in range(count)
            if 8 + (index + 1) * size <= len(data)
        }
        return "macho", cpus
    if data[:2] == b"MZ" and len(data) >= 64:
        offset = struct.unpack_from("<I", data, 0x3C)[0]
        if data[offset : offset + 4] == b"PE\x00\x00":
            return "pe", {struct.unpack_from("<H", data, offset + 4)[0]}
    return None


def is_native_candidate(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith(NATIVE_SUFFIXES) or ".so." in name


def native_mismatches(plugin_dir: Path, os_name: str, arch: str) -> list[str]:
    expected_format, expected_machine = TARGETS[(os_name, arch)]
    problems = []
    for path in sorted(plugin_dir.rglob("*")):
        relative = path.relative_to(plugin_dir).as_posix()
        if not path.is_file() or not is_native_candidate(relative):
            continue
        if relative.startswith(MULTI_ARCH_ALLOWLIST):
            continue
        with path.open("rb") as handle:
            header = handle.read(4096)
        identity = binary_identity(header)
        if identity is None:
            problems.append(f"{relative}: unrecognized native binary format")
        elif identity[0] != expected_format or expected_machine not in identity[1]:
            machines = ", ".join(hex(machine) for machine in sorted(identity[1]))
            problems.append(
                f"{relative}: {identity[0]} [{machines}], expected {expected_format} [{hex(expected_machine)}]"
            )
    return problems


def build_provider(version: str, os_name: str, arch: str, out_dir: Path) -> Path:
    if (os_name, arch) not in TARGETS:
        raise SystemExit(f"Unsupported target {os_name}-{arch}")
    version = normalize_version(version)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        temp_dir = Path(temp)
        source = temp_dir / "source"
        source.mkdir()
        shutil.copy2(ROOT / "pyproject.toml", source / "pyproject.toml")
        shutil.copy2(ROOT / "README.md", source / "README.md")
        shutil.copytree(
            ROOT / "provider",
            source / "provider",
            ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "*.pyc"),
        )
        substitute_version(source / "pyproject.toml", version)
        substitute_version(source / "provider" / PACKAGE_NAME / "__main__.py", version)

        plugin_dir = temp_dir / PLUGIN_DIR_NAME
        command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--target", str(plugin_dir)]
        brokerless = (os_name, arch) in BROKERLESS_TARGETS
        if brokerless:
            stubs = temp_dir / "stubs"
            stubs.mkdir()
            write_broker_stub(stubs)
            constraints = temp_dir / "constraints.txt"
            constraints.write_text(f"pymsalruntime=={BROKER_STUB_VERSION}\n", encoding="utf-8")
            command += ["--find-links", str(stubs), "--constraint", str(constraints)]
        env = {**os.environ, "PIP_USER": "0"}
        subprocess.run([*command, str(source)], check=True, env=env)
        if brokerless:
            remove_broker_runtime(plugin_dir)

        shutil.copy2(ROOT / "schema.json", plugin_dir / "schema.json")
        shutil.copy2(ROOT / "PulumiPlugin.yaml", plugin_dir / "PulumiPlugin.yaml")
        (plugin_dir / "__main__.py").write_text(MAIN_PY, encoding="utf-8", newline="\n")
        venv_bin = plugin_dir / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        for name in ("python3", "python"):
            (venv_bin / name).write_text(VENV_SHIM, encoding="utf-8", newline="\n")
        (plugin_dir / PLUGIN_DIR_NAME).write_text(WRAPPER, encoding="utf-8", newline="\n")
        if os_name == "windows":
            (plugin_dir / f"{PLUGIN_DIR_NAME}.cmd").write_text(WINDOWS_WRAPPER, encoding="utf-8", newline="")

        problems = native_mismatches(plugin_dir, os_name, arch)
        if problems:
            raise SystemExit("Native binaries do not match the target:\n  " + "\n  ".join(problems))

        archive = out_dir / f"{PLUGIN_DIR_NAME}-v{version}-{os_name}-{arch}.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for path in sorted(plugin_dir.rglob("*")):
                relative = path.relative_to(plugin_dir).as_posix()
                info = tar.gettarinfo(str(path), arcname=f"{PLUGIN_DIR_NAME}/{relative}")
                info.mode = 0o755 if path.is_dir() or relative in EXECUTABLES else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if path.is_file():
                    with path.open("rb") as handle:
                        tar.addfile(info, handle)
                else:
                    tar.addfile(info)
    return archive


def archive_entries(path: Path):
    """Yield (name, reader) pairs for files in a supported package archive."""
    name = path.name.lower()
    if name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path) as archive:
            for member in archive:
                if member.isfile():
                    yield member.name, lambda member=member, archive=archive: archive.extractfile(member).read()
    elif name.endswith((".whl", ".zip", ".nupkg", ".jar")):
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                if not info.is_dir():
                    yield info.filename, lambda info=info, archive=archive: archive.read(info)
    else:
        yield path.name, path.read_bytes


def inspection_scope(package: Path, entry: str) -> bool:
    """Plugin archives bundle third-party dependencies; inspect only this project's files."""
    if not package.name.startswith(PLUGIN_DIR_NAME):
        return True
    parts = PurePosixPath(entry).parts
    return len(parts) == 2 or (len(parts) > 2 and parts[1] == PACKAGE_NAME)


def inspect_content(name: str, data: bytes) -> list[str]:
    problems = []
    if b"\x00" in data[:8192]:
        return problems
    for match in GUID.finditer(data):
        if match.group(0).lower() not in ALLOWED_GUIDS:
            problems.append(f"{name}: GUID-like identifier at byte {match.start()}")
    for match in TENANT_HOST.finditer(data):
        if match.group(1).lower() not in ALLOWED_HOST_LABELS:
            problems.append(f"{name}: tenant host name at byte {match.start()}")
    return problems


def inspect_packages(paths: list[Path]) -> list[str]:
    problems = []
    files = [
        file for path in paths for file in ([path] if path.is_file() else sorted(path.rglob("*"))) if file.is_file()
    ]
    for package in files:
        for entry, read in archive_entries(package):
            if not inspection_scope(package, entry):
                continue
            label = f"{package.name}!{entry}" if entry != package.name else entry
            if FORBIDDEN_PATH.search(entry):
                problems.append(f"{label}: forbidden path")
                continue
            problems.extend(inspect_content(label, read()))
    return problems


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(directory: Path, version: str, sha: str, out: Path) -> dict:
    files = {
        path.relative_to(directory).as_posix(): sha256(path)
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.resolve() != out.resolve()
    }
    manifest = {"mode": "build", "version": f"v{normalize_version(version)}", "sha": sha, "files": files}
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_manifest(directory: Path, manifest_path: Path, version: str) -> list[str]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    if manifest.get("mode") != "build":
        problems.append("manifest was not produced by a build-mode run")
    if manifest.get("version") != f"v{normalize_version(version)}":
        problems.append(f"manifest version {manifest.get('version')} does not match requested version")
    if not re.fullmatch(r"[0-9a-f]{40}", manifest.get("sha", "")):
        problems.append("manifest has no full commit SHA")
    expected = manifest.get("files", {})
    actual = {
        path.relative_to(directory).as_posix(): path
        for path in directory.rglob("*")
        if path.is_file() and path.resolve() != manifest_path.resolve()
    }
    for name in sorted(set(expected) - set(actual)):
        problems.append(f"missing artifact: {name}")
    for name in sorted(set(actual) - set(expected)):
        problems.append(f"unexpected artifact: {name}")
    for name in sorted(set(expected) & set(actual)):
        if sha256(actual[name]) != expected[name]:
            problems.append(f"checksum mismatch: {name}")
    return problems


def fail_on(problems: list[str], heading: str) -> None:
    if problems:
        print(heading, file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        raise SystemExit(1)


PLUGIN_RUNTIME_CHECK = """
import importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
from {package}.__main__ import VERSION
from azure.identity import ClientSecretCredential, DefaultAzureCredential
ClientSecretCredential("tenant", "client", "secret")
DefaultAzureCredential()
print(json.dumps({{"version": VERSION, "broker_runtime": importlib.util.find_spec("pymsalruntime") is not None}}))
""".format(package=PACKAGE_NAME)


def smoke_test(archive: Path, version: str, os_name: str, arch: str, work: Path) -> list[str]:
    """Run the extracted plugin through the Pulumi CLI and check its runtime contract."""
    version = normalize_version(version)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(work, filter="data")
    plugin_dir = work / PLUGIN_DIR_NAME
    problems = native_mismatches(plugin_dir, os_name, arch)

    pulumi = shutil.which("pulumi")
    if pulumi is None:
        return [*problems, "pulumi CLI not found on PATH"]
    env = {**os.environ, "PULUMI_SKIP_UPDATE_CHECK": "true", "PIP_USER": "0"}
    result = subprocess.run([pulumi, "package", "get-schema", str(plugin_dir)], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        return [*problems, f"pulumi package get-schema failed:\n{result.stderr[-4000:]}"]
    schema = json.loads(result.stdout)
    expected = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
    for key in ("name", "resources", "functions"):
        produced = schema.get(key)
        wanted = expected.get(key)
        if isinstance(wanted, dict):
            produced, wanted = sorted(produced or {}), sorted(wanted)
        if produced != wanted:
            problems.append(f"schema {key} served by the plugin does not match schema.json")

    check = subprocess.run(
        [sys.executable, "-I", "-c", PLUGIN_RUNTIME_CHECK, str(plugin_dir)], capture_output=True, text=True, env=env
    )
    if check.returncode != 0:
        return [*problems, f"plugin runtime check failed:\n{check.stderr[-4000:]}"]
    runtime = json.loads(check.stdout.strip().splitlines()[-1])
    if runtime["version"] != version:
        problems.append(f"provider reports version {runtime['version']}, expected {version}")
    if (os_name, arch) in BROKERLESS_TARGETS and runtime["broker_runtime"]:
        problems.append("brokerless target still bundles pymsalruntime")
    return problems


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build-provider")
    build.add_argument("--version", required=True)
    build.add_argument("--os", required=True, choices=sorted({os_name for os_name, _ in TARGETS}))
    build.add_argument("--arch", required=True, choices=sorted({arch for _, arch in TARGETS}))
    build.add_argument("--out", required=True, type=Path)

    native = commands.add_parser("verify-native")
    native.add_argument("plugin_dir", type=Path)
    native.add_argument("--os", required=True)
    native.add_argument("--arch", required=True)

    smoke = commands.add_parser("smoke-test")
    smoke.add_argument("archive", type=Path)
    smoke.add_argument("--version", required=True)
    smoke.add_argument("--os", required=True)
    smoke.add_argument("--arch", required=True)
    smoke.add_argument("--work", required=True, type=Path)

    inspect = commands.add_parser("inspect")
    inspect.add_argument("paths", nargs="+", type=Path)

    manifest = commands.add_parser("manifest")
    manifest.add_argument("directory", type=Path)
    manifest.add_argument("--version", required=True)
    manifest.add_argument("--sha", required=True)
    manifest.add_argument("--out", required=True, type=Path)

    verify = commands.add_parser("verify-manifest")
    verify.add_argument("directory", type=Path)
    verify.add_argument("--manifest", required=True, type=Path)
    verify.add_argument("--version", required=True)

    args = parser.parse_args(argv)
    if args.command == "build-provider":
        print(build_provider(args.version, args.os, args.arch, args.out))
    elif args.command == "verify-native":
        fail_on(native_mismatches(args.plugin_dir, args.os, args.arch), "Native binaries do not match the target:")
    elif args.command == "smoke-test":
        fail_on(
            smoke_test(args.archive, args.version, args.os, args.arch, args.work), "Provider archive smoke test failed:"
        )
        print(f"{args.archive.name}: schema, version and credentials verified.")
    elif args.command == "inspect":
        fail_on(inspect_packages(args.paths), "Release packages contain disallowed content:")
        print("No local config, test data, or tenant identifiers found.")
    elif args.command == "manifest":
        manifest_data = write_manifest(args.directory, args.version, args.sha, args.out)
        print(f"Wrote {len(manifest_data['files'])} checksums to {args.out}")
    elif args.command == "verify-manifest":
        fail_on(
            verify_manifest(args.directory, args.manifest, args.version), "Release bundle does not match its manifest:"
        )
        print("Release bundle matches its manifest.")


if __name__ == "__main__":
    main()
