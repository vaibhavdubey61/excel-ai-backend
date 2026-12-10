"""
env_loader.py

Loads KEY=VALUE pairs from the project's .env file into os.environ WITHOUT overriding
variables that are already set by the real environment (shell, Render dashboard, tests).

Import this module before any module that reads configuration at import time:

    import env_loader  # noqa: F401  (must stay the first project import)
"""
import os

_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
_loaded = False


def load_env_file(path: str = _ENV_PATH) -> None:
    global _loaded
    if not os.path.exists(path):
        _loaded = True
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, value)
    except Exception:
        pass
    _loaded = True


if not _loaded:
    load_env_file()
