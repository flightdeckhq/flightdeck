"""Where a test run reads tiktoken's encodings is chosen once, before any
test runs, and stays put (tests/tiktoken_cache.py)."""

from __future__ import annotations

import importlib.util
import os
from typing import TYPE_CHECKING

import pytest

from flightdeck_sensor.providers import openai as openai_provider
from tests import tiktoken_cache

if TYPE_CHECKING:
    from pathlib import Path


def _directory_with_a_file(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "9b5ad71b2ce5302211f9c61530b329a4922fc6a4").write_bytes(b"x")
    return str(path)


@pytest.fixture
def no_bundles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Neither litellm nor llama_index installed, and an empty default
    cache."""
    monkeypatch.setattr(tiktoken_cache, "_package_directory", lambda name: None)
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tiktoken_cache.tempfile, "gettempdir", lambda: str(temp))
    return temp


@pytest.mark.parametrize(
    "variable", ["TIKTOKEN_CACHE_DIR", "CUSTOM_TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"]
)
def test_a_cache_the_developer_names_is_the_runs(
    variable: str, no_bundles: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named by any of the variables tiktoken or litellm read, it wins
    over the bundled copies, and tiktoken and litellm are both pointed at
    it."""
    monkeypatch.setattr(tiktoken_cache, "_package_directory", lambda name: str(tmp_path))
    named = str(tmp_path / "mine")
    environ = {variable: named}
    chosen = tiktoken_cache.fix_for_the_run(environ)
    assert chosen == tiktoken_cache.TiktokenCache(named, f"${variable}")
    assert environ["TIKTOKEN_CACHE_DIR"] == environ["CUSTOM_TIKTOKEN_CACHE_DIR"] == named


@pytest.mark.parametrize(
    ("installed", "relative"),
    [
        ("litellm", "litellm_core_utils/tokenizers"),
        ("llama_index.core", "_static/tiktoken_cache"),
    ],
)
def test_a_bundled_copy_is_the_runs_from_the_start(
    installed: str,
    relative: str,
    no_bundles: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy litellm or llama_index would point tiktoken at on its first
    token count is the run's before any test runs; litellm's first."""
    root = tmp_path / installed
    bundled = _directory_with_a_file(root / relative)
    monkeypatch.setattr(
        tiktoken_cache,
        "_package_directory",
        lambda name: str(root) if name == installed else None,
    )
    environ: dict[str, str] = {}
    chosen = tiktoken_cache.fix_for_the_run(environ)
    assert chosen.directory == bundled
    assert installed in chosen.source
    assert environ["TIKTOKEN_CACHE_DIR"] == environ["CUSTOM_TIKTOKEN_CACHE_DIR"] == bundled


def test_tiktokens_own_cache_is_the_runs_when_nothing_else_is(no_bundles: Path) -> None:
    cached = _directory_with_a_file(no_bundles / "data-gym-cache")
    environ: dict[str, str] = {}
    assert tiktoken_cache.fix_for_the_run(environ).directory == cached
    assert environ["TIKTOKEN_CACHE_DIR"] == cached


def test_with_no_cache_to_be_had_nothing_is_set(no_bundles: Path) -> None:
    """No variable, no bundle, an empty default cache: tiktoken has no
    encoding for any test, and the run says why."""
    environ: dict[str, str] = {}
    chosen = tiktoken_cache.fix_for_the_run(environ)
    assert chosen.directory is None
    assert environ == {}
    assert "no tiktoken cache, litellm or llama_index" in chosen.source


def test_an_empty_variable_is_not_a_cache(no_bundles: Path) -> None:
    """tiktoken reads an empty ``TIKTOKEN_CACHE_DIR`` as caching off; it
    names no directory to read from."""
    assert tiktoken_cache.choose({"TIKTOKEN_CACHE_DIR": ""}).directory is None


def test_the_runs_cache_stays_put_when_litellm_counts_tokens() -> None:
    """litellm points ``TIKTOKEN_CACHE_DIR`` at its own copy on its first
    token count unless ``CUSTOM_TIKTOKEN_CACHE_DIR`` names another: in
    this run it changes nothing."""
    run = tiktoken_cache.RUN
    assert run is not None
    if run.directory is None:
        assert "TIKTOKEN_CACHE_DIR" not in os.environ or not os.environ["TIKTOKEN_CACHE_DIR"]
        return
    assert os.environ["TIKTOKEN_CACHE_DIR"] == run.directory
    if importlib.util.find_spec("litellm") is None:
        pytest.skip("litellm is not installed in this lane")
    import litellm

    litellm.token_counter(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])
    assert os.environ["TIKTOKEN_CACHE_DIR"] == run.directory


def test_tiktoken_counts_in_every_test_of_a_run_with_its_encodings() -> None:
    """With the run's cache holding the encoding, tiktoken counts, from the
    first test on; without one the reason names what the run lacks."""
    run = tiktoken_cache.RUN
    assert run is not None
    reason = tiktoken_cache.cannot_encode("gpt-4o-mini")
    if run.directory is None:
        assert reason is not None
        assert "tiktoken has no encodings in this run" in reason
        return
    if reason is not None:
        pytest.skip(reason)
    count = openai_provider._try_tiktoken_count([{"role": "user", "content": "hi"}], "gpt-4o-mini")
    assert count is not None


def test_a_test_can_make_tiktoken_unavailable_for_itself(tiktoken_unavailable: None) -> None:
    """The estimate's fallback path, taken on purpose: tiktoken fails to
    load an encoding, as with none cached, even one this process loaded
    already, and the sensor estimates by characters."""
    assert (
        openai_provider._try_tiktoken_count([{"role": "user", "content": "hi"}], "gpt-4o-mini")
        is None
    )
    provider = openai_provider.OpenAIProvider(capture_prompts=False)
    _count, source = provider.estimate_tokens(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert source == "heuristic"
