
from fedi.tasks import BACKOFF_BASE, _calc_backoff


def test_calc_backoff_jitter(monkeypatch):
    monkeypatch.setattr("fedi.tasks.random.uniform", lambda a, b: 1.1)
    assert _calc_backoff(3) == int(round((BACKOFF_BASE ** 3) * 1.1))
