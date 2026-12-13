from risk import plan, budget, charge, mark, correlated


def test_limits():
    def order(exposures=[], stop=99):
        return plan(
            "A", "Buy", 100, stop, 1, 100, 0.001, 500, 0.0075, 0.1, 10, exposures, {}
        )

    p = order()
    assert p["risk"] == 3.75 and p["leverage"] == 8 and p["liquidation"] < 97
    assert order([("B", 4, 10)])["risk"] <= 1
    assert not order([("B", 5, 10)]) and not order([("A", 1, 200)])
    assert not order(stop=60)
    x = {i * 3600: i for i in range(720)}
    assert correlated("A", "B", {"A": x, "B": {i: -v for i, v in x.items()}})
    assert not correlated("A", "B", {"A": x, "B": {i: v % 2 for i, v in x.items()}})


def test_latch_and_funding():
    assert budget(0.5, 1, 0.15) == 0 and budget(0.5, 1, 0) == 0.0075
    g = {}
    for loss in (-85, 0):
        mark(
            dict(initial_balance=500, total_pnl=0, daily_pnl=0),
            [dict(current_pnl=loss)],
            g,
        )
    assert g["halted"]
    p = dict(side="Sell", qty=2, timestamp=1)
    for t in (2, 10, 11):
        charge(p, dict(next_funding=10, funding=0.01, mark=100), t)
    assert p["meta"]["funding"] == -2
