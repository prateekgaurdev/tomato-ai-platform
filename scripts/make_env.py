"""Create .env from .env.example with fresh random secrets. Never overwrites a value that is already set.

    python scripts/make_env.py [NAME=value ...]
"""
import pathlib
import secrets
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
RANDOM = {"POSTGRES_PASSWORD": 24, "READONLY_DB_PASSWORD": 24, "INTERNAL_KEY": 32, "AGENT_GATEWAY_KEY": 32, "SESSION_SECRET": 32,
          "ADMIN_PASSWORD": 12, "JUDGE_PASSWORD": 9, "MCP_TOKEN": 24}


def read(path: pathlib.Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf8").splitlines() if path.exists() else []
    return dict(x.split("=", 1) for x in lines if "=" in x and not x.startswith("#"))


def main() -> None:
    env, given = ROOT / ".env", dict(a.split("=", 1) for a in sys.argv[1:])
    old, out = read(env), []
    for line in (ROOT / ".env.example").read_text(encoding="utf8").splitlines():
        if "=" in line and not line.startswith("#"):
            name, default = line.split("=", 1)
            value = given.get(name) or old.get(name) or default
            if not value and name in RANDOM:
                value = ("tmk_" if name == "AGENT_GATEWAY_KEY" else "") + secrets.token_hex(RANDOM[name])
            line = f"{name}={value}"
        out.append(line)
    env.write_text("\n".join(out) + "\n", encoding="utf8", newline="\n")
    env.chmod(0o600)
    empty = [k for k, v in read(env).items() if not v]
    print("wrote .env", "| still empty: " + ", ".join(empty) if empty else "| complete")


if __name__ == "__main__":
    main()
