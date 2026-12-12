"""Keep the test suite away from the developer's installed data and preferences."""

import os
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config: pytest.Config) -> None:
    if "DATA_DIR" in os.environ:
        return
    data = TemporaryDirectory(prefix="tsp-test-data-")
    os.environ["DATA_DIR"] = data.name

    def cleanup() -> None:
        os.environ.pop("DATA_DIR", None)
        data.cleanup()

    config.add_cleanup(cleanup)
