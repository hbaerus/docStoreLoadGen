"""`mlg conntest`: quick connection test for the settings (before `setup`).

* ADMIN over TLS (python-oracledb thin) - required
* MongoDB API host reachable on 27017 with TLS - required
* demo user through the MongoDB API - WARN only, never fails (exists only after `setup`)
"""
from __future__ import annotations

import socket
import ssl
import time

from . import color, conn, workload
from .config import Config, ecpu_check, is_free


def run(cfg: Config) -> int:
    rc = 0
    t = time.perf_counter()
    try:
        with conn.admin_sql(cfg) as c, c.cursor() as cur:
            cur.execute("""select (select value from v$parameter where name = 'cpu_count'),
                                  (select version_full from v$instance), sys_context('userenv', 'service_name'),
                                  sys_context('userenv', 'instance_name')
                           from dual""")
            cpus, ver, svc, inst = cur.fetchone()
        print(f"PASS  ADMIN connection ({(time.perf_counter() - t) * 1000:.0f} ms): version {ver}, service {svc}")
        ok, msg = ecpu_check(int(cpus), inst)
        if ok and is_free(inst):
            print(color.line("WARN", f"WARN  {msg}"))
        else:
            print(color.line("PASS" if ok else "FAIL", f"{'PASS' if ok else 'FAIL'}  database size: {msg}"))
        rc = 0 if ok else 1
    except Exception as e:  # noqa: BLE001
        rc = 1
        print(color.line("FAIL", f"FAIL  ADMIN connection: {str(e).splitlines()[0][:300]}"))
        print(color.line("FAIL", "      check the TLS connect string (_tp service), the ADMIN password, the network ACL"))
    t = time.perf_counter()
    try:
        with socket.create_connection((cfg.mongo_host, 27017), timeout=10) as s, \
                ssl.create_default_context().wrap_socket(s, server_hostname=cfg.mongo_host):
            pass
        print(f"PASS  MongoDB API host {cfg.mongo_host}:27017 reachable, TLS ok "
              f"({(time.perf_counter() - t) * 1000:.0f} ms)")
    except Exception as e:  # noqa: BLE001
        rc = 1
        print(color.line("FAIL", f"FAIL  MongoDB API host {cfg.mongo_host}:27017: {e}"))
        print(color.line("FAIL", "      host part only (no mongodb://, no port), "
                                 "e.g. ABC-MYDB.adb.us-sanjose-1.oraclecloudapps.com"))
    if rc == 0:
        try:
            db = conn.mdb(cfg)
            db.command("ping")
            print(f"PASS  demo user {cfg.app_user} logs in through the MongoDB API")
            lat = workload.measure_latency(db)
            if lat is not None and lat > workload.CALIBRATED_LATENCY_MS:
                print(color.line("WARN", f"WARN  client latency to the MongoDB API {lat:.0f} ms - the kit was measured "
                                         "at ~10 ms: the background stays below its target and the scenarios are weaker "
                                         "than in RUNBOOK.md. Use a database in a region close to this client"))
            elif lat is not None:
                print(f"PASS  client latency to the MongoDB API {lat:.0f} ms")
        except Exception as e:  # noqa: BLE001
            print(color.line("WARN", f"WARN  demo user {cfg.app_user} cannot log in yet "
                                     f"({str(e).splitlines()[0][:120]}) - normal before 'Set up the demo schema'"))
    return rc
