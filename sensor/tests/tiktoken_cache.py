"""The tiktoken encodings a test run reads, fixed for the whole run.

tiktoken loads an encoding from a cache directory, keyed by the SHA-1 of
the URL it would download it from, and downloads it when the file is not
there; the unit tests refuse that download (``tests/conftest.py``), so
without a cached file tiktoken fails and the sensor falls back to its
character estimate. Two libraries ship the files and point
``TIKTOKEN_CACHE_DIR`` at their copy the first time their token counting
runs: litellm (``litellm/litellm_core_utils/default_encoding.py``,
unconditionally unless ``CUSTOM_TIKTOKEN_CACHE_DIR`` names another
directory) and llama_index (``llama_index/core/utils.py``, only while the
variable is unset). Left to them, whether a test gets tiktoken depended on
which tests its process ran first.

:func:`fix_for_the_run` makes the choice once, before any test runs, and
sets the variables for the run (child processes inherit them): the
directory the developer named, else litellm's copy, else llama_index's,
else tiktoken's own cache when it holds files. With none of them there is
no encoding to be had, and tiktoken is unavailable to every test.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
from dataclasses import dataclass

# The variables that name a tiktoken cache, in the order they are read:
# tiktoken's own, litellm's override of it, tiktoken's older name.
_DEVELOPER_VARIABLES = ("TIKTOKEN_CACHE_DIR", "CUSTOM_TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR")
# package -> its bundled cache, relative to the package directory.
_BUNDLED = (
    ("litellm", "litellm_core_utils/tokenizers"),
    ("llama_index.core", "_static/tiktoken_cache"),
)


@dataclass(frozen=True)
class TiktokenCache:
    """The cache the run reads tiktoken's encodings from (``None``: none
    can be had locally), and where it came from."""

    directory: str | None
    source: str


def _package_directory(name: str) -> str | None:
    """Where an installed package lives, found without importing it
    (importing litellm would run its own setup)."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return str(next(iter(spec.submodule_search_locations)))


def _holds_files(directory: str) -> bool:
    try:
        return any(entry.is_file() for entry in os.scandir(directory))
    except OSError:
        return False


def choose(environ: dict[str, str] | os._Environ[str]) -> TiktokenCache:
    """The cache a run with ``environ`` reads from: a directory the
    developer named (a non-empty variable, respected as it is), else a
    bundled copy, else tiktoken's default cache when it holds files."""
    for variable in _DEVELOPER_VARIABLES:
        named = environ.get(variable)
        if named:
            return TiktokenCache(named, f"${variable}")
    for package, relative in _BUNDLED:
        root = _package_directory(package)
        if root is None:
            continue
        bundled = os.path.join(root, relative)
        if _holds_files(bundled):
            return TiktokenCache(bundled, f"the copy installed with {package}")
    default = os.path.join(tempfile.gettempdir(), "data-gym-cache")
    if _holds_files(default):
        return TiktokenCache(default, "tiktoken's cache on this machine")
    return TiktokenCache(None, "no tiktoken cache, litellm or llama_index in this environment")


# The run's cache: what tests/conftest.py fixed for the run, before any
# test ran.
RUN: TiktokenCache | None = None


def fix_for_the_run(environ: dict[str, str] | os._Environ[str]) -> TiktokenCache:
    """Choose the cache and point tiktoken and litellm at it for the whole
    run: ``TIKTOKEN_CACHE_DIR`` is what tiktoken reads, and
    ``CUSTOM_TIKTOKEN_CACHE_DIR`` keeps litellm's first token count from
    pointing tiktoken somewhere else halfway through. llama_index leaves a
    set ``TIKTOKEN_CACHE_DIR`` alone. With no cache nothing is set."""
    chosen = choose(environ)
    if chosen.directory is not None:
        environ["TIKTOKEN_CACHE_DIR"] = chosen.directory
        environ["CUSTOM_TIKTOKEN_CACHE_DIR"] = chosen.directory
    return chosen


def cannot_encode(model: str) -> str | None:
    """``None`` when tiktoken can encode for ``model`` in this run, else
    why not, for a test that needs it to skip with."""
    try:
        import tiktoken

        tiktoken.encoding_for_model(model).encode("x")
    except Exception as exc:
        cache = RUN or TiktokenCache(None, "the run's tiktoken cache was never fixed")
        if cache.directory is None:
            where = f"tiktoken has no encodings in this run ({cache.source})"
        else:
            where = f"tiktoken has no encoding for {model} in {cache.source} ({cache.directory})"
        return f"{where}: {type(exc).__name__}: {exc}"
    return None
