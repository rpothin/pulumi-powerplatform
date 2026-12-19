"""Tests for Python SDK compatibility normalization."""

import subprocess
import sys
from pathlib import Path


def test_normalization_restores_aliases_idempotently(tmp_path):
    package_dir = tmp_path / "rpothin_powerplatform"
    package_dir.mkdir()
    inputs = package_dir / "_inputs.py"
    inputs.write_text(
        "__all__ = [\n    'DataverseArgs',\n    'DataverseArgsDict',\n]\n\n"
        "class DataverseArgs:\n    pass\n\nDataverseArgsDict = dict\n\n\n",
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "normalize-python-sdk.py"

    subprocess.run([sys.executable, str(script), str(tmp_path)], check=True)
    normalized = inputs.read_text(encoding="utf-8")
    subprocess.run([sys.executable, str(script), str(tmp_path)], check=True)

    assert inputs.read_text(encoding="utf-8") == normalized
    namespace = {}
    exec(normalized, namespace)
    assert "EnvironmentDataverseArgs" in namespace["__all__"]
    assert "EnvironmentDataverseArgsDict" in namespace["__all__"]
    assert namespace["EnvironmentDataverseArgs"] is namespace["DataverseArgs"]
    assert namespace["EnvironmentDataverseArgsDict"] is namespace["DataverseArgsDict"]
