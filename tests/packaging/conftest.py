"""Packaging tests. Registers the ``docker`` marker of the tests that need a
Docker daemon (spec docker-deploy-hardening task 17.3). Task 1.1 moves the
marker registration to one place for the whole suite."""


def pytest_configure(config):
    config.addinivalue_line("markers", "docker: needs a reachable Docker daemon, skipped otherwise")
