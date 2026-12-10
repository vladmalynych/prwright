"""prwright: turns owner approvals into tested pull requests."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("prwright")
except PackageNotFoundError:  # imported from a source tree that was never installed
    __version__ = "0+unknown"
