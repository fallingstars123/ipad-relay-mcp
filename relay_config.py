"""Settings and logging shared by the PC-side modules. Standard library only.

All settings come from environment variables, so existing setups keep working:

  IPAD_IP                       iPad LAN address (required for iPad calls)
  IPAD_RELAY_HOME               state folder, default %LOCALAPPDATA%\\aShellRelay
  IPAD_RELAY_ALLOWED_DIRS       folders that file transfer may read or write, separated
                                by os.pathsep (';' on Windows). Unset = transfer disabled
  IPAD_RELAY_MAX_TRANSFER_MB    largest single file to transfer, default 64
  IPAD_RELAY_IPAD_QUOTA_MB      most space the iPad workspace may use, default 256
  IPAD_RELAY_ENABLE_CODEX       set to 1 to enable the experimental Codex delegation tool
  IPAD_RELAY_CODEX_SANDBOX      sandbox requested from Codex on the iPad, default read-only
  IPAD_RELAY_LOG_LEVEL          log file level, default INFO (OFF disables the file)
  IPAD_RELAY_LOCAL_PYTHON       Python used for local tasks, default this interpreter
"""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path


def home() -> Path:
    custom = os.environ.get("IPAD_RELAY_HOME")
    if custom:
        return Path(custom)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "aShellRelay"


def flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def number(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return value


def local_python() -> str:
    import sys
    custom = os.environ.get("IPAD_RELAY_LOCAL_PYTHON", "").strip()
    if custom and not Path(custom).is_file():
        raise ValueError(f"IPAD_RELAY_LOCAL_PYTHON is not a file: {custom}")
    return custom or sys.executable


def allowed_dirs() -> list[Path]:
    raw = os.environ.get("IPAD_RELAY_ALLOWED_DIRS", "")
    dirs = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if part:
            path = Path(part).expanduser().resolve()
            if not path.is_dir():
                raise ValueError(f"IPAD_RELAY_ALLOWED_DIRS entry is not a folder: {part}")
            dirs.append(path)
    return dirs


_logger_home = None


def logger() -> logging.Logger:
    """Log to a rotating file in the state folder. Never log tokens or task source.
    Set IPAD_RELAY_LOG_LEVEL=OFF to disable the file."""
    global _logger_home
    log = logging.getLogger("ipad_relay")
    current = (home(), os.environ.get("IPAD_RELAY_LOG_LEVEL", "INFO").upper())
    if _logger_home == current:
        return log
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()
    _logger_home = current
    log.setLevel(logging.DEBUG)
    log.propagate = False
    if current[1] == "OFF":
        log.addHandler(logging.NullHandler())
        return log
    try:
        folder = home() / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(folder / "ipad-relay.log", maxBytes=1_000_000, backupCount=3,
                                      encoding="utf-8")
        handler.setLevel(os.environ.get("IPAD_RELAY_LOG_LEVEL", "INFO").upper())
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
    except OSError:
        log.addHandler(logging.NullHandler())
    return log
