"""Load credentials through separate native helpers, never through shell arguments."""
import subprocess
from pathlib import Path


def recall_key(helper, app_id, *, store=None):
    executable = Path(helper).with_name("mtgbuddy-recall-keychain")
    return app_secret(executable, app_id, store=store, label="Recall Tokyo API Key")


def app_secret(helper, app_id, *, store=None, label="Aparecium App Secret"):
    executable = Path(helper).resolve()
    action = "read" if store is None else "write"
    try:
        result = subprocess.run(
            [str(executable), action, app_id],
            input=store.encode("utf-8") if store is not None else b"",
            capture_output=True, timeout=90, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("macOS Keychain helper is unavailable or awaiting authorization") from None
    if result.returncode:
        diagnostic = result.stderr.decode("ascii", errors="ignore").strip()
        if diagnostic == "macOS Keychain status: -25300":
            raise ValueError(f"{label} has not been saved in macOS Keychain")
        raise ValueError(f"macOS Keychain rejected access to the {label}")
    if store is None:
        try:
            secret = result.stdout.decode("utf-8")
        except UnicodeError:
            raise ValueError(f"invalid {label} in macOS Keychain") from None
        if not secret.strip():
            raise ValueError(f"{label} is empty")
        return secret
    return None
