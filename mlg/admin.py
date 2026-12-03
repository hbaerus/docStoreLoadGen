"""Idempotent setup / teardown of the demo schema (runs as ADMIN via SQL).

The workload, scenarios and bottom-up demo run through the MongoDB API as the app user. Other ADMIN uses:
conntest / check / doctor (read-only), cleanup (kills the demo user's orphaned sessions) and the UI's
monitoring connection - see README, "What ADMIN is used for".
"""
from __future__ import annotations

import re

import oracledb

from . import color
from .config import Config
from .conn import admin_sql

# Privileges the app user needs for the MongoDB API (per ADB documentation).
API_GRANTS = ["SODA_APP", "CREATE SESSION", "CREATE TABLE"]
# Optional: parallel index creation through the API.
OPTIONAL_GRANTS = ["EXECUTE ON CS_SESSION"]
# Diagnostics, so the demo can pull SQL Monitor / ASH / AWR via $sql in mongosh.
DIAG_GRANTS = [
    "SELECT_CATALOG_ROLE",
    "EXECUTE ON DBMS_SQLTUNE",
    "EXECUTE ON DBMS_WORKLOAD_REPOSITORY",
    "ADVISOR",
]


def _ident(name: str) -> str:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name):
        raise ValueError(f"invalid user name: {name!r}")
    return name


def _pw(pw: str) -> str:
    if '"' in pw:
        raise ValueError("password must not contain double quotes")
    return pw


def _exec(cur, sql: str, label: str, results: list, optional: bool = False) -> bool:
    try:
        cur.execute(sql)
        results.append(("OK", label))
        return True
    except oracledb.DatabaseError as e:
        msg = str(e).splitlines()[0]
        results.append(("WARN" if optional else "FAIL", f"{label}: {msg}"))
        return False


def _print(results: list) -> int:
    width = max(len(s) for s, _ in results)
    for status, text in results:
        print(color.line(status, f"  [{status:<{width}}] {text}"))
    return 1 if any(s == "FAIL" for s, _ in results) else 0


def info(cur) -> dict:
    cur.execute("select banner_full from v$version")
    banner = cur.fetchone()[0]
    cur.execute("select parameter_value from dba_auto_index_config "
                "where parameter_name = 'AUTO_INDEX_MODE'")
    row = cur.fetchone()
    auto_idx = row[0] if row else "n/a"
    cur.execute("select parameter_name, parameter_value from dba_sql_management_config "
                "where parameter_name like 'AUTO_SPM%'")
    spm = dict(cur.fetchall())
    return {"banner": banner, "auto_index_mode": auto_idx, "auto_spm": spm}


def setup(cfg: Config, diag: bool = True, auto_index_off: bool = True) -> int:
    user, pw = _ident(cfg.app_user), _pw(cfg.app_password)
    res: list = []
    with admin_sql(cfg) as con, con.cursor() as cur:
        i = info(cur)
        print(f"Database : {i['banner']}")
        if "26" not in i["banner"]:
            res.append(("WARN", "database banner does not mention 26ai; kit assumes 26ai"))

        cur.execute("select count(*) from dba_users where username = :u", u=user)
        existed = cur.fetchone()[0] > 0
        _exec(cur, f'create user if not exists {user} identified by "{pw}"',
              f"user {user} already exists - its password is not known, so it is set again" if existed
              else f"user {user} created", res)
        # An existing user's password may be anything: always set the one from .env, then prove it by logging in
        reuse_refused = False
        try:
            cur.execute(f'alter user {user} identified by "{pw}"')
            res.append(("OK", "password set to the demo user password from .env"))
        except oracledb.DatabaseError as e:
            if "ORA-28007" in str(e):   # in the password history - not necessarily the current password
                reuse_refused = True
                res.append(("INFO", "password: the database refuses to set this password again (ORA-28007, "
                                    "password history) - the login check below shows whether it is the current one"))
            else:
                res.append(("FAIL", f"password: {str(e).splitlines()[0]}"))
        _exec(cur, f"alter user {user} account unlock", "account unlocked", res)
        _exec(cur, f"alter user {user} quota unlimited on data", "quota on DATA", res)
        for g in API_GRANTS:
            _exec(cur, f"grant {g} to {user}", f"grant {g}", res)
        try:                            # needs CREATE SESSION (granted just above)
            oracledb.connect(user=user, password=pw, dsn=cfg.oracle_dsn).close()
            res.append(("OK", f"{user} logs in with the demo user password from .env"))
        except oracledb.DatabaseError as e:
            hint = (" The database refuses to reuse that password (password history): enter a different "
                    "demo user password in step 0 (or clear it to have one generated) and run setup again."
                    if reuse_refused else "")
            res.append(("FAIL", f"{user} cannot log in with the demo user password from .env: "
                                f"{str(e).splitlines()[0].rstrip('.')}.{hint}"))
        for g in OPTIONAL_GRANTS:
            _exec(cur, f"grant {g} to {user}", f"grant {g}", res, optional=True)
        if diag:
            for g in DIAG_GRANTS:
                _exec(cur, f"grant {g} to {user}", f"grant {g} (diagnostics)", res, optional=True)

        _exec(cur, f"""
            begin
              ords_admin.enable_schema(
                p_enabled             => true,
                p_schema              => '{user}',
                p_url_mapping_type    => 'BASE_PATH',
                p_url_mapping_pattern => '{user.lower()}',
                p_auto_rest_auth      => true);
              commit;
            end;""", "ORDS-enabled schema", res)

        if auto_index_off and i["auto_index_mode"] != "OFF":
            _exec(cur, "begin dbms_auto_index.configure('AUTO_INDEX_MODE','OFF'); end;",
                  f"AUTO_INDEX_MODE {i['auto_index_mode']} -> OFF", res)
        else:
            res.append(("OK", f"AUTO_INDEX_MODE = {i['auto_index_mode']}"))
        for k, v in i["auto_spm"].items():
            res.append(("INFO", f"{k} = {v}  (automatic SPM can change plans; noted, not changed)"))
    print(f"Setup for {user}:")
    return _print(res)


def teardown(cfg: Config) -> int:
    user = _ident(cfg.app_user)
    res: list = []
    with admin_sql(cfg) as con, con.cursor() as cur:
        cur.execute("select count(*) from dba_users where username = :u", u=user)
        if cur.fetchone()[0] == 0:
            print(f"Teardown: user {user} does not exist - nothing to do.")
            return 0
        _exec(cur, f"alter user {user} account lock", "account locked", res)
        cur.execute("select sid, serial# from v$session where username = :u", u=user)
        for sid, serial in cur.fetchall():
            _exec(cur, f"alter system kill session '{sid},{serial}' immediate",
                  f"killed session {sid},{serial}", res, optional=True)
        _exec(cur, f"drop user if exists {user} cascade", f"dropped user {user}", res)
    print(f"Teardown for {user}:")
    return _print(res)
