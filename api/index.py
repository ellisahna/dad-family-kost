"""Vercel Python Serverless Function entrypoint forwarding requests to KostAppHandler."""

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import KostAppHandler
from db import DEFAULT_DB_PATH, init_db


class handler(KostAppHandler):
    """Vercel serverless HTTP handler inheriting DAD Family Kost routing & RBAC."""

    @property
    def db_path(self) -> str:
        if not os.path.exists(DEFAULT_DB_PATH):
            init_db(DEFAULT_DB_PATH)
        return DEFAULT_DB_PATH

    def log_message(self, format: str, *args) -> None:
        return
