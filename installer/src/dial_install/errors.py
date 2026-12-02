"""Exceptions carrying customer-readable messages."""

from __future__ import annotations


class InstallerError(Exception):
    """A problem the customer can act on. `hint` says how."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


SESSION_MARKERS = ("Error when retrieving credentials", "ExpiredToken", "security token included in the request is expired",
                   "Token has expired", "InvalidClientTokenId")


def is_session_problem(text: str) -> bool:
    """True when an aws failure is the login (session, token) running out, not a problem with what was asked."""
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in SESSION_MARKERS)


class SessionExpired(InstallerError):
    """The AWS login ran out (CloudShell sessions do). What was started in AWS carries on without us."""

    def __init__(self) -> None:
        super().__init__(
            "Your AWS session expired (CloudShell logins last a limited time).\n"
            "Nothing was lost: whatever CloudFormation was creating keeps going by itself.",
            "Open CloudShell again, go to the same folder and run the same command. It checks what is already done, says what it "
            "continues with, and carries on until everything is finished.")


class CommandError(InstallerError):
    """An external command (aws, kubectl, helm) failed."""

    def __init__(self, argv: list[str], returncode: int, stderr: str) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr.strip()
        head = " ".join(argv[:3])
        super().__init__(f"command failed ({returncode}): {head} ...\n{self.stderr}")
