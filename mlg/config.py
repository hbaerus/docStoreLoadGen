"""Configuration from environment variables (see .env.example)."""
from __future__ import annotations

import os
import sys
import urllib.parse
from dataclasses import dataclass


def _req(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        sys.exit(f"ERROR: environment variable {name} is not set (see .env.example)")
    return v


@dataclass(frozen=True)
class Config:
    mongo_host: str          # <prefix>-<dbname>.adb.<region>.oraclecloudapps.com
    oracle_dsn: str          # TLS connect string from the ADB console (_tp service)
    admin_password: str
    app_user: str
    app_password: str
    load_balanced: str       # "true" | "false" | "auto"

    @property
    def db_name(self) -> str:
        # Mongo API database name == Oracle schema name (case-insensitive)
        return self.app_user.lower()

    def mongo_uri(self, load_balanced: bool) -> str:
        u = urllib.parse.quote_plus(self.app_user)
        p = urllib.parse.quote_plus(self.app_password)
        lb = "true" if load_balanced else "false"
        return (
            f"mongodb://{u}:{p}@{self.mongo_host}:27017/{self.db_name}"
            f"?authMechanism=PLAIN&authSource=$external&tls=true"
            f"&retryWrites=false&loadBalanced={lb}"
        )


def _load_env_file(path: str = ".env") -> None:
    """Populate os.environ from a podman-style env file (KEY=VALUE, no shell parsing).

    Values are taken verbatim (connect descriptors contain parentheses), so the same
    file works with `podman run --env-file` and with a plain local run.
    Variables already set in the environment win.
    """
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


# Database sizes the workload presets were measured and tuned on. On Autonomous AI Database
# cpu_count = ECPU / 2 (measured: 4 ECPU -> 2, 8 ECPU -> 4). Compute auto scaling must be off.
SUPPORTED_ECPU = (4, 8)


# Always Free Autonomous AI Database: instance_name starts with 'f'. cpu_count 2, at most 30 simultaneous
# database sessions (documented Always Free limit). PX servers are not always allocated: the same MEDIUM
# statement got 0 of 4 requested PX servers twice (right after heavy load) and 4 of 4 three times later;
# with PX it is not faster (2 CPUs).
# The kit then uses its own measured profile (workload.FREE_INTENSITY, scenarios.FREE_STREAMS).
SIZE_SQL = ("select (select to_number(value) from v$parameter where name = 'cpu_count') cpus, "
            "sys_context('userenv', 'instance_name') inst from dual")


def is_free(instance_name: str | None) -> bool:
    return bool(instance_name) and instance_name[:1].lower() == "f"


FREE_WARNING = "Always Free database does not guarantee performance or resources"


def ecpu_check(cpu_count: int, instance_name: str | None = None) -> tuple[bool, str]:
    """(supported?, message). Always Free is supported (own profile) but reported as WARN by the callers."""
    if is_free(instance_name):
        return True, FREE_WARNING
    ecpu = int(cpu_count) * 2
    ok = ecpu in SUPPORTED_ECPU
    return ok, (f"{ecpu} ECPU (cpu_count {cpu_count})" + ("" if ok else
                " - not supported: the kit requires 4 or 8 ECPU (8 recommended), compute auto scaling off, "
                "or an Always Free database"))


# Settings the control-plane UI can edit (secrets are write-only there).
EDITABLE = ("MLG_MONGO_HOST", "MLG_ORACLE_DSN", "MLG_ADMIN_PASSWORD", "MLG_APP_USER", "MLG_APP_PASSWORD")
SECRETS = ("MLG_ADMIN_PASSWORD", "MLG_APP_PASSWORD")


def env_path() -> str:
    return os.environ.get("MLG_ENV_FILE", ".env")


def read_env_file(path: str | None = None) -> dict[str, str]:
    path = path or env_path()
    out: dict[str, str] = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    return out


def write_env_file(updates: dict[str, str], path: str | None = None) -> None:
    """Update KEY=VALUE lines in place (comments and other keys stay), append missing keys,
    and apply the new values to this process's environment."""
    path = path or env_path()
    for k, v in updates.items():                  # one value per line: no line breaks smuggled into .env
        if any(c in str(v) for c in "\r\n\x00"):
            raise ValueError(f"{k}: line breaks are not allowed")
    lines = open(path, encoding="utf-8").read().splitlines() if os.path.isfile(path) else []
    done = set()
    for i, line in enumerate(lines):
        st = line.strip()
        if st and not st.startswith("#") and "=" in st:
            k = st.split("=", 1)[0].strip()
            if k in updates:
                lines[i] = f"{k}={updates[k]}"
                done.add(k)
    lines += [f"{k}={v}" for k, v in updates.items() if k not in done]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    for k, v in updates.items():
        os.environ[k] = v


def missing() -> list[str]:
    _load_env_file(env_path())
    return [k for k in ("MLG_MONGO_HOST", "MLG_ORACLE_DSN", "MLG_ADMIN_PASSWORD")
            if not os.environ.get(k, "").strip()]


def mongo_host(value: str) -> str:
    """Host from whatever was pasted: the console's public URL
    (mongodb://[user:password@]HOST:27017/[user]?...), host:port, or the bare host."""
    import re
    v = value.strip()
    v = v.split("://", 1)[-1]                 # scheme
    v = v.rsplit("@", 1)[-1]                  # [user:password@] or user:pw@
    m = re.search(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+", v)
    return m.group(0) if m else v


def generate_password(user: str) -> str:
    """Autonomous password rules: 12-30 chars, upper + lower + digit, no double quote, not the user name."""
    import secrets
    import string
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(20))
        if (any(c.isupper() for c in pw) and any(c.islower() for c in pw) and any(c.isdigit() for c in pw)
                and user.lower() not in pw.lower()):
            return pw


def ensure_app_password() -> None:
    """The demo user's password is optional: generate one and keep it in .env (the kit and
    ./mlg.sh mongosh read it from there)."""
    if os.environ.get("MLG_APP_PASSWORD", "").strip():
        return
    user = os.environ.get("MLG_APP_USER", "MLG").strip().upper() or "MLG"
    pw = generate_password(user)
    try:
        write_env_file({"MLG_APP_PASSWORD": pw})
        print("Generated a password for the demo user and stored it in .env", file=sys.stderr)
    except OSError:
        os.environ["MLG_APP_PASSWORD"] = pw   # not persisted: valid for this process only


def load(strict: bool = True) -> Config | None:
    """strict=False returns None instead of exiting when required settings are missing."""
    _load_env_file(env_path())
    if not strict and missing():
        return None
    ensure_app_password()
    return Config(
        mongo_host=mongo_host(_req("MLG_MONGO_HOST")),
        oracle_dsn=_req("MLG_ORACLE_DSN"),
        admin_password=_req("MLG_ADMIN_PASSWORD"),
        app_user=os.environ.get("MLG_APP_USER", "MLG").strip().upper(),
        app_password=_req("MLG_APP_PASSWORD"),
        load_balanced=os.environ.get("MLG_LOAD_BALANCED", "auto").strip().lower(),
    )
