"""The per-tenant event budget (app/fairness.py), with a fake clock."""
from app.fairness import MAX_BATCH, EventBudget


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_budget_counts_events_not_requests():
    clock = Clock()
    b = EventBudget(events_per_second=6000, processes=3, clock=clock)  # 2,000/s here, burst 5,000
    assert b.check("a", 5000) == 0          # one full batch fits the burst
    assert b.check("a", 500) >= 1           # the next 500 events do not
    clock.t = 0.25                          # 500 tokens back after a quarter second
    assert b.check("a", 500) == 0
    assert b.check("a", 1) >= 1


def test_tenants_have_separate_budgets():
    b = EventBudget(events_per_second=6000, processes=3, clock=Clock())
    assert b.check("a", 5000) == 0
    assert b.check("a", 100) >= 1
    assert b.check("b", 5000) == 0          # a's flood does not spend b's budget


def test_retry_after_says_how_long_to_wait():
    clock = Clock()
    b = EventBudget(events_per_second=3000, processes=3, clock=clock)  # 1,000/s here
    assert b.check("a", MAX_BATCH) == 0
    assert b.check("a", 3000) == 3          # 3,000 events at 1,000/s


def test_largest_batch_always_fits_eventually():
    b = EventBudget(events_per_second=30, processes=3, clock=Clock())  # tiny rate
    assert b.capacity >= MAX_BATCH
    assert b.check("a", MAX_BATCH) == 0


def test_empty_bucket_is_reported_before_the_body_is_read():
    clock = Clock()
    b = EventBudget(events_per_second=6000, processes=3, clock=clock)
    assert b.empty("a") == 0                # never seen: not empty
    b.check("a", 5000)
    assert b.empty("a") >= 1                # spent: turn the next request away early
    clock.t = 0.1
    assert b.check("a", 500) >= 1           # 200 tokens back, 500 refused...
    assert b.empty("a") >= 1                # ...so the next one is refused before parsing
    clock.t = 0.3
    assert b.empty("a") == 0                # 600 tokens: a 500-event batch fits again
