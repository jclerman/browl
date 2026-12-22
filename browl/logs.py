"""The app's logging: plain text to stderr, for `docker compose logs`. uvicorn sets up only its own loggers."""

import logging


def configure() -> None:
    """Have the app's process log browl's lines from INFO, and other packages' from WARNING.

    Other packages' INFO includes httpx2's line for each request to Fuseki.
    """
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("browl").setLevel(logging.INFO)
