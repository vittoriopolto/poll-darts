import pytest

from pdc import pdcapi, schedule


@pytest.fixture(autouse=True)
def no_pdc_calendar(monkeypatch):
    """Il tabellone legge il calendario PDC: nei test niente rete (chi lo prova rimette schedule.fetch)."""
    async def down(*_):
        raise pdcapi.FetchError("test")
    monkeypatch.setattr(schedule, "fetch", down)
