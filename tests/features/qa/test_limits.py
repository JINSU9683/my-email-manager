from mailmgr.features.qa.domain.limits import Budget, next_strategy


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


def test_strategy_order_once_each() -> None:
    assert next_strategy((), new_query="새 검색", can_relax=True) == "rewrite"
    assert next_strategy(("rewrite",), new_query="또 다른 검색", can_relax=True) == "relax"
    assert next_strategy(("rewrite", "relax"), can_relax=True) == "okf"
    assert next_strategy(("rewrite", "relax", "okf"), new_query="새 검색", can_relax=True) is None
    assert next_strategy((), can_relax=True) == "relax"
    assert next_strategy(()) == "okf"
