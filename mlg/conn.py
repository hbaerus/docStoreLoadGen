"""Connections: MongoDB API (app user) and Oracle SQL (ADMIN, python-oracledb thin)."""
from __future__ import annotations

from typing import Optional

import oracledb
from pymongo import MongoClient
from pymongo.database import Database

from .config import Config

_mongo_client: Optional[MongoClient] = None
_lb_used: Optional[bool] = None


def _try_mongo(cfg: Config, lb: bool) -> MongoClient:
    from .diag import listeners             # failed commands -> reports/diag/ (disk only)
    c = MongoClient(cfg.mongo_uri(lb), serverSelectionTimeoutMS=15000,
                    connectTimeoutMS=15000, appname="docStoreLoadGen", event_listeners=listeners())
    c[cfg.db_name].command("ping")
    return c


def mongo(cfg: Config) -> MongoClient:
    """Return a connected client. MLG_LOAD_BALANCED=auto tries true, then false."""
    global _mongo_client, _lb_used
    if _mongo_client is not None:
        return _mongo_client
    order = {"true": [True], "false": [False]}.get(cfg.load_balanced, [True, False])
    last: Exception | None = None
    for lb in order:
        try:
            _mongo_client, _lb_used = _try_mongo(cfg, lb), lb
            return _mongo_client
        except Exception as e:  # noqa: BLE001 - report the last failure
            last = e
    raise RuntimeError(f"MongoDB API connection failed (loadBalanced tried: {order}): {last}")


def close_mongo() -> None:
    """Close the cached client (ends its server sessions); the next mdb() connects anew."""
    global _mongo_client
    if _mongo_client is not None:
        _mongo_client.close()
        _mongo_client = None


def load_balanced_used() -> Optional[bool]:
    return _lb_used


def mdb(cfg: Config) -> Database:
    return mongo(cfg)[cfg.db_name]


def admin_sql(cfg: Config) -> oracledb.Connection:
    """ADMIN connection over TLS (requires 'mTLS not required' on the ADB)."""
    return oracledb.connect(user="ADMIN", password=cfg.admin_password, dsn=cfg.oracle_dsn)


def sql_rows(db: Database, sql: str) -> list[dict]:
    """Run SQL through the MongoDB API $sql stage as the app user."""
    return list(db.aggregate([{"$sql": sql}]))
