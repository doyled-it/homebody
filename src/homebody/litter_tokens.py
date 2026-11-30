"""The Whisker token file: ``state_dir/litter-tokens.json``, mode 0600.

Only the token set is stored, never the password. Writes are atomic (temp file,
fsync, replace). Nothing here logs token content.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

from homebody.litter_link import Tokens

log = logging.getLogger(__name__)

FILE_NAME = "litter-tokens.json"
_KEYS = ("access_token", "id_token", "refresh_token")


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Tokens | None:
        """The saved tokens, or None when missing, damaged, the wrong shape or
        readable by anyone but the owner. Never raises."""
        try:
            mode = stat.S_IMODE(self.path.stat().st_mode)
            if mode & 0o077:
                log.warning("litter token file is too open and is ignored")
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            log.warning("litter token file unreadable: %s", type(error).__name__)
            return None
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), str) and data[k] for k in _KEYS
        ):
            log.warning("litter token file has the wrong shape and is ignored")
            return None
        return {k: data[k] for k in _KEYS}

    def save(self, tokens: Tokens) -> None:
        """Write atomically at mode 0600. Raises OSError on failure (the message
        holds no token content)."""
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / (self.path.name + ".tmp")
        payload = json.dumps({k: tokens[k] for k in _KEYS if k in tokens})
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as error:
            log.warning("litter token file not removed: %s", type(error).__name__)
