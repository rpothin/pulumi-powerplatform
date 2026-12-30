"""Tests for release artifact verification and the two-stage release workflow."""

import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yaml"

spec = importlib.util.spec_from_file_location("release_artifacts", ROOT / "scripts" / "release-artifacts.py")
ra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ra)


def elf(machine: int) -> bytes:
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[5] = 1
    struct.pack_into("<H", header, 18, machine)
    return bytes(header)


def macho_fat(*cpus: int) -> bytes:
    header = struct.pack(">II", 0xCAFEBABE, len(cpus))
    return header + b"".join(struct.pack(">IIIII", cpu, 0, 0, 0, 0) for cpu in cpus)


def pe(machine: int) -> bytes:
    header = bytearray(256)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 128)
    header[128:132] = b"PE\x00\x00"
    struct.pack_into("<H", header, 132, machine)
    return bytes(header)


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class TestNativeBinaries:
    def test_rejects_binaries_built_for_another_target(self, tmp_path):
        write(tmp_path / "ok" / "_speedups.cpython-311-aarch64-linux-gnu.so", elf(183))
        write(tmp_path / "bad" / "_cffi_backend.cpython-311-x86_64-linux-gnu.so", elf(62))
        write(tmp_path / "lib" / "libfoo.so.1", b"not a binary")

        problems = ra.native_mismatches(tmp_path, "linux", "arm64")

        assert len(problems) == 2
        assert any("bad/_cffi_backend" in problem and "0x3e" in problem for problem in problems)
        assert any("libfoo.so.1: unrecognized" in problem for problem in problems)

    def test_accepts_matching_and_universal_binaries(self, tmp_path):
        write(tmp_path / "a.cpython-311-darwin.so", macho_fat(0x01000007, 0x0100000C))
        write(tmp_path / "b.pyd", pe(0x8664))

        assert ra.native_mismatches(tmp_path, "darwin", "arm64") == ["b.pyd: pe [0x8664], expected macho [0x100000c]"]
        assert ra.native_mismatches(tmp_path, "darwin", "amd64") == ["b.pyd: pe [0x8664], expected macho [0x1000007]"]

    def test_ignores_vendored_multi_arch_debugger_helpers(self, tmp_path):
        write(tmp_path / "debugpy" / "_vendored" / "attach_x86.dll", pe(0x14C))

        assert ra.native_mismatches(tmp_path, "windows", "amd64") == []

    def test_cli_exits_non_zero_on_mismatch(self, tmp_path):
        write(tmp_path / "x.pyd", pe(0x8664))

        with pytest.raises(SystemExit) as error:
            ra.main(["verify-native", str(tmp_path), "--os", "linux", "--arch", "arm64"])
        assert error.value.code == 1


class TestPackageInspection:
    def make_wheel(self, path: Path, files: dict[str, str]) -> Path:
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return path

    def test_flags_local_config_tests_and_tenant_identifiers(self, tmp_path):
        wheel = self.make_wheel(
            tmp_path / "pkg-1.0-py3-none-any.whl",
            {
                "pkg/.env": "X=1",
                "pkg/Pulumi.dev.yaml": "config: {}",
                "pkg/tests/test_x.py": "",
                "pkg/a.py": "ENV = '11111111-2222-3333-4444-555555555555'",
                "pkg/b.py": "URL = 'https://mytenant.crm4.dynamics.com/'",
            },
        )

        problems = ra.inspect_packages([wheel])

        assert {problem.split("!", 1)[1].split(":")[0] for problem in problems} == {
            "pkg/.env",
            "pkg/Pulumi.dev.yaml",
            "pkg/tests/test_x.py",
            "pkg/a.py",
            "pkg/b.py",
        }

    def test_allows_documented_placeholders(self, tmp_path):
        wheel = self.make_wheel(
            tmp_path / "pkg-1.0-py3-none-any.whl",
            {
                "pkg/a.py": (
                    "ZERO = '00000000-0000-0000-0000-000000000000'\n"
                    "UNKNOWN = '04da6b54-80e4-46f7-96ec-b56ff0331ba9'\n"
                    "URL = 'https://org123.crm.dynamics.com/'\n"
                ),
            },
        )

        assert ra.inspect_packages([wheel]) == []

    def test_plugin_archive_inspects_only_project_files(self, tmp_path):
        archive = tmp_path / f"{ra.PLUGIN_DIR_NAME}-v1.0.0-linux-amd64.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, content in {
                f"{ra.PLUGIN_DIR_NAME}/certifi/tests/x.py": b"",
                f"{ra.PLUGIN_DIR_NAME}/vendor/ids.py": b"'11111111-2222-3333-4444-555555555555'",
                f"{ra.PLUGIN_DIR_NAME}/{ra.PACKAGE_NAME}/tests/x.py": b"",
            }.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))

        problems = ra.inspect_packages([archive])

        assert len(problems) == 1
        assert f"{ra.PACKAGE_NAME}/tests/x.py: forbidden path" in problems[0]


class TestManifest:
    def test_detects_tampering_missing_and_unexpected_files(self, tmp_path):
        bundle = tmp_path / "bundle"
        write(bundle / "provider" / "a.tar.gz", b"a")
        write(bundle / "sdk" / "python" / "b.whl", b"b")
        manifest = bundle / "manifest.json"
        ra.write_manifest(bundle, "v1.2.3", "a" * 40, manifest)
        assert ra.verify_manifest(bundle, manifest, "v1.2.3") == []

        write(bundle / "provider" / "a.tar.gz", b"changed")
        (bundle / "sdk" / "python" / "b.whl").unlink()
        write(bundle / "extra.txt", b"x")

        assert ra.verify_manifest(bundle, manifest, "v1.2.3") == [
            "missing artifact: sdk/python/b.whl",
            "unexpected artifact: extra.txt",
            "checksum mismatch: provider/a.tar.gz",
        ]

    def test_rejects_a_different_version(self, tmp_path):
        manifest = tmp_path / "manifest.json"
        ra.write_manifest(tmp_path, "1.2.3", "b" * 40, manifest)

        assert json.loads(manifest.read_text())["version"] == "v1.2.3"
        assert ra.verify_manifest(tmp_path, manifest, "v1.2.4") == [
            "manifest version v1.2.3 does not match requested version"
        ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shim")
def test_venv_shim_does_not_resolve_to_itself_when_first_on_path(tmp_path):
    bin_dir = tmp_path / "plugin" / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "python3"
    shim.write_text(ra.VENV_SHIM, encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    result = subprocess.run(
        [str(shim), "-c", "import sys; print(sys.path[1])"], capture_output=True, text=True, env=env, timeout=30
    )

    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).resolve() == (tmp_path / "plugin").resolve()


def test_broker_placeholder_wheel_satisfies_msal_broker_range(tmp_path):
    specifiers = pytest.importorskip("packaging.specifiers")
    wheel = ra.write_broker_stub(tmp_path)

    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(f"pymsalruntime-{ra.BROKER_STUB_VERSION}.dist-info/METADATA").decode()
        assert not [name for name in archive.namelist() if not name.split("/")[0].endswith(".dist-info")]

    assert f"Version: {ra.BROKER_STUB_VERSION}" in metadata
    assert ra.BROKER_STUB_VERSION in specifiers.SpecifierSet(">=0.20,<0.21")


class TestReleaseWorkflow:
    @pytest.fixture(scope="class")
    def jobs(self):
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    @staticmethod
    def ancestors(jobs, name):
        needs = jobs[name].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return set(needs).union(*(TestReleaseWorkflow.ancestors(jobs, need) for need in needs))

    def test_registry_environment_names_are_unchanged(self, jobs):
        environments = {job["environment"]["name"] for job in jobs.values() if "environment" in job}
        assert environments == {"pypi", "npmjs", "nuget", "maven"}

    def test_build_mode_cannot_tag_or_publish(self, jobs):
        assert jobs["validate"]["if"] == "inputs.mode == 'build'"
        assert jobs["verify-build"]["if"] == "inputs.mode == 'publish'"
        for name, job in jobs.items():
            if name == "verify-build" or "verify-build" in self.ancestors(jobs, name):
                continue
            assert "validate" in self.ancestors(jobs, name) or name == "validate", name
            permissions = job.get("permissions", {})
            assert "environment" not in job, name
            assert permissions.get("contents") != "write", name
            assert "id-token" not in permissions, name

    def test_publish_jobs_release_prebuilt_artifacts(self, jobs):
        for name, job in jobs.items():
            if not (name.startswith("publish-") or name in {"create-pre-release", "promote-release"}):
                continue
            assert "verify-build" in self.ancestors(jobs, name), name
            steps = job["steps"]
            assert not any(str(step.get("uses", "")).startswith("actions/checkout") for step in steps), name
            commands = "\n".join(step.get("run", "") for step in steps)
            for build_command in ("npm run build", "python -m build", "dotnet pack", "gradle "):
                assert build_command not in commands, (name, build_command)

    def test_provider_targets_build_on_native_runners(self, jobs):
        matrix = jobs["build-provider"]["strategy"]["matrix"]["include"]
        runners = {(entry["os"], entry["arch"]): entry["runner"] for entry in matrix}
        assert set(runners) == set(ra.TARGETS)
        assert runners == {
            ("linux", "amd64"): "ubuntu-latest",
            ("linux", "arm64"): "ubuntu-24.04-arm",
            ("darwin", "amd64"): "macos-15-intel",
            ("darwin", "arm64"): "macos-latest",
            ("windows", "amd64"): "windows-latest",
        }
