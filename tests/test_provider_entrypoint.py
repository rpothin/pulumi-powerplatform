"""Tests for the Pulumi provider entry point."""

import importlib.util
import shutil
from pathlib import Path

from rpothin_powerplatform.__main__ import VERSION

ROOT = Path(__file__).parents[1]


def test_provider_version_uses_release_placeholder() -> None:
    """The release build must replace the provider's development version."""
    assert VERSION == "0.0.0"


def test_release_build_substitutes_provider_version(tmp_path) -> None:
    """Provider archives must advertise the same version as their release tag."""
    spec = importlib.util.spec_from_file_location("release_artifacts", ROOT / "scripts" / "release-artifacts.py")
    release_artifacts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release_artifacts)
    main_py = tmp_path / "__main__.py"
    shutil.copy2(ROOT / "provider" / "rpothin_powerplatform" / "__main__.py", main_py)

    release_artifacts.substitute_version(main_py, "1.2.3")

    assert 'VERSION = "1.2.3"' in main_py.read_text(encoding="utf-8")
