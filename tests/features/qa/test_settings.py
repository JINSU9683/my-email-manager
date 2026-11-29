from dataclasses import replace

import pytest
from pydantic import ValidationError

from mailmgr.features.qa.settings import Limits, load_limits, save_limits


def test_parallel_subagents_default_off_and_roundtrip(qa_store):
    limits = load_limits(qa_store.config)
    assert limits.parallel_subagents == "off"
    save_limits(qa_store.config, replace(limits, parallel_subagents="auto"))
    assert load_limits(qa_store.config).parallel_subagents == "auto"


def test_limits_roundtrip_and_bounds(qa_store):
    assert load_limits(qa_store.config) == Limits(20, 300)  # 2026-11-29 기본 20회
    save_limits(qa_store.config, Limits(8, 600))
    assert load_limits(qa_store.config) == Limits(8, 600)
    with pytest.raises(ValidationError):
        save_limits(qa_store.config, Limits(21, 90))
