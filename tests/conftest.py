import os
import tempfile

# Keep tests away from the real database, the real API key and live Hardcover syncs.
os.environ["BOOKSTATS_DATA"] = tempfile.mkdtemp(prefix="bookstats-test-")
os.environ.pop("HARDCOVER_API_KEY", None)
os.environ.pop("HARDCOVER_TOKEN", None)
for k in ("ABS_URL", "ABS_API_TOKEN", "ABS_LIBRARIES"):
    os.environ.pop(k, None)

import pytest  # noqa: E402

from app import hardcover  # noqa: E402

hardcover.ENV_FILES.clear()


@pytest.fixture(autouse=True)
def no_live_sync(monkeypatch):
    from app import main
    monkeypatch.setattr(main, "start_sync", lambda *a, **k: False)
