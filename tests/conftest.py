

import pytest

@pytest.fixture(autouse=True)
def _clear_rate_limits():
    try:
        from backend.app import db
        with db() as c:
            c.execute("DELETE FROM rate_limits")
    except Exception:
        pass
    yield
