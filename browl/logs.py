"""The logging of browl's processes: plain text to stderr, for `docker compose logs`."""

import logging


def configure(others: int = logging.WARNING) -> None:
    """Have this process log browl's lines from INFO, and other packages' from a level.

    For the app, which uvicorn runs, setting up only its own loggers, that's WARNING: other packages' INFO includes
    httpx2's line for each request to Fuseki. A process run as `python -m browl.…` needs INFO, as its main module's
    logger, `__main__`, isn't one of browl's by name.
    """
    logging.basicConfig(level=others, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("browl").setLevel(logging.INFO)
