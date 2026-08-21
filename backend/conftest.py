"""Root conftest.

Its only job is to register the shared database fixtures as a plugin so that
``tests/integration``, ``tests/security`` and ``tests/concurrency`` all see them.

A ``conftest.py`` inside ``tests/integration`` would scope those fixtures to that
directory alone, and the security and concurrency suites need the same two-tenant
seed. ``pytest_plugins`` is only honoured in the rootdir conftest, which is why
this file exists rather than the fixtures simply living in ``tests/conftest.py``
— keeping them in a named module also makes it obvious that they are shared
infrastructure rather than incidental helpers.
"""

pytest_plugins = ("tests.db_fixtures",)
