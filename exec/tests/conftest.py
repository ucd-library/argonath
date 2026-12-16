import pytest

from digtk.lib import derivative


@pytest.fixture(autouse=True)
def no_gold_mirror(monkeypatch):
    """Stub gold mirroring so silver writes never reach CaskFS.

    Tests read the recorded silver paths from the returned list.
    """
    calls = []

    def fake_mirror(silver_path, opts={}):
        calls.append((silver_path, opts))
        return None

    monkeypatch.setattr(derivative, "mirror_to_gold", fake_mirror)
    return calls
