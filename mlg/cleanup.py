"""Orphaned transactions of the demo user.

When a client dies or is interrupted while a MongoDB API request runs inside a transaction (scenario C
waits on row locks inside transactions), the request can finish on the server after the client is gone:
the pooled ORDS session then holds an open transaction - and its row locks - until the API times it out
(measured: ~14 min). Everything that needs those rows or an exclusive moment on the collection waits:
createIndex / dropIndex (fix B, reset), the next scenario C, updates of the hot documents.

Our own transactions last well under a second, so an idle session with a transaction older than 10
seconds is an orphan. ADMIN kills it. Never use a smaller age: the API's pooled sessions are shared with
the background workload, whose in-flight requests briefly show an open transaction too.
"""
from __future__ import annotations

from . import conn
from .config import Config


def kill_orphans(cfg: Config, min_age_s: int = 10, quiet: bool = False, sweep_s: float = 0) -> int:
    min_age_s = max(10, min_age_s)
    """Kill idle demo-user sessions holding a transaction older than min_age_s.
    sweep_s > 0: keep sweeping that long - after an interrupted scenario C, requests that were still
    waiting for a row lock acquire it one after the other and become orphans themselves."""
    import time
    killed, end = 0, time.time() + sweep_s
    try:
        with conn.admin_sql(cfg) as c, c.cursor() as cur:
            while True:
                cur.execute("""select s.sid, s.serial#, round((sysdate - t.start_date) * 86400) age_s
                               from v$session s join v$transaction t on t.ses_addr = s.saddr
                               where s.username = :u and s.status = 'INACTIVE'
                                 and t.start_date <= sysdate - :a / 86400""", u=cfg.app_user, a=min_age_s)
                for sid, serial, age in cur.fetchall():
                    try:
                        cur.execute(f"alter system kill session '{int(sid)},{int(serial)}' immediate")
                        killed += 1
                        print(f"  killed orphaned transaction: session {sid},{serial}, open for {age} s", flush=True)
                    except Exception as e:  # noqa: BLE001 - already gone
                        print(f"  (session {sid},{serial}: {str(e).splitlines()[0][:80]})", flush=True)
                if time.time() >= end:
                    break
                time.sleep(2)
    except Exception as e:  # noqa: BLE001 - cleanup must never break the caller
        print(f"  (orphan cleanup skipped: {str(e).splitlines()[0][:150]})", flush=True)
    if not killed and not quiet:
        print("  no orphaned transactions", flush=True)
    return killed
