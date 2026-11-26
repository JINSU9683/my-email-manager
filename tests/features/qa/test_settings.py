import pytest
from pydantic import ValidationError

from mailmgr.features.qa.settings import Limits, load_limits, save_limits


def test_limits_roundtrip_and_bounds(qa_store):
    assert load_limits(qa_store.config) == Limits(8, 300)
    save_limits(qa_store.config, Limits(20, 600))
    assert load_limits(qa_store.config) == Limits(20, 600)
    with pytest.raises(ValidationError):
        save_limits(qa_store.config, Limits(21, 90))
