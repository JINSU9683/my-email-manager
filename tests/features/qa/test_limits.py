from mailmgr.features.qa.domain.limits import MAX_RESEARCH, Budget, next_strategy


def test_budget_calls_and_time() -> None:
    clock = [0.0]
    budget = Budget(max_calls=2, time_limit_s=90, clock=lambda: clock[0])
    assert budget.take_call() and budget.take_call()
    assert not budget.take_call() and budget.calls == 2
    assert budget.time_left() == 90
    clock[0] = 90
    assert budget.exhausted and budget.time_left() == 0
    assert budget.time_left(final=True) == 60
    clock[0] = 151
    assert budget.time_left(final=True) == 0


def test_next_strategy_order() -> None:
    assert MAX_RESEARCH == 2
    assert next_strategy(0, (), new_query="새 검색", has_filters=True) == "rewrite"
    assert next_strategy(1, ("rewrite",), has_filters=True) == "relax"
    assert next_strategy(1, ("rewrite",), has_filters=False) == "okf"
    assert next_strategy(0, (), new_query="", has_filters=True) == "relax"
    assert next_strategy(0, (), has_filters=False) == "okf"
    assert next_strategy(2, (), new_query="새 검색", has_filters=True) is None
