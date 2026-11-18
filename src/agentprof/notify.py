"""macOS Notification Center banners: agentprof's one user-facing side effect (SPEC §M.9).

Text is passed to ``osascript`` as arguments, never spliced into the script, so process names
cannot change what runs. The call does not wait, so a slow Notification Center never stalls the
collector cycle.
"""

from __future__ import annotations

import subprocess

_SCRIPT = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"


def notify_macos(title: str, message: str) -> None:
    subprocess.Popen(
        ["/usr/bin/osascript", "-e", _SCRIPT, title, message],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
