import csv
import logging
import os
from logging.handlers import RotatingFileHandler

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


LOG_FILE = "tracker.log"


def create_http_session(headers):
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(("GET", "POST")),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session = requests.Session()
    session.headers.update(headers)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def configure_logging():
    logger = logging.getLogger("vectaria_tracker")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(console)
        logger.addHandler(file_handler)

    return logger


def ensure_csv_schema(path, headers):
    if not os.path.isfile(path):
        return
    if os.path.getsize(path) == 0:
        with open(path, "w", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(headers)
        return

    with open(path, "r", newline="", encoding="utf-8") as file:
        reader = csv.reader(file)
        existing_headers = next(reader, [])
        if existing_headers == headers:
            return
        rows = list(csv.DictReader(file, fieldnames=existing_headers))

    target_headers = list(headers)
    target_headers.extend(
        header for header in existing_headers if header not in target_headers
    )
    temporary_path = path + ".tmp"
    with open(temporary_path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=target_headers)
        writer.writeheader()
        for row in rows:
            writer.writerow({header: row.get(header, "") for header in target_headers})
    os.replace(temporary_path, path)
