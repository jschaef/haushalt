import logging

from haushalt_api.main import HEALTH_PATH, SuccessfulHealthCheckFilter


def _record(path: str, status: int) -> logging.LogRecord:
    # the argument layout uvicorn uses for its access log
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", path, "1.1", status),
        None,
    )


def test_successful_health_check_is_dropped():
    assert SuccessfulHealthCheckFilter().filter(_record(HEALTH_PATH, 200)) is False


def test_failed_health_check_is_kept():
    assert SuccessfulHealthCheckFilter().filter(_record(HEALTH_PATH, 503)) is True


def test_other_paths_are_kept():
    assert SuccessfulHealthCheckFilter().filter(_record("/api/v1/purchases", 200)) is True
    assert SuccessfulHealthCheckFilter().filter(_record("/api/v1/healthz", 200)) is True


def test_filter_is_installed_on_the_uvicorn_access_logger():
    filters = logging.getLogger("uvicorn.access").filters
    assert any(isinstance(f, SuccessfulHealthCheckFilter) for f in filters)
