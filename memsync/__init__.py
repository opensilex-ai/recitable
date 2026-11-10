"""Long-term memory for coding agents, kept in the user's own Git store and indexed on each machine."""

EXIT_OK = 0
EXIT_INVALID = 2
EXIT_CONFLICT = 3
EXIT_OFFLINE = 4
EXIT_INDEX = 5
EXIT_DIRTY = 6
EXIT_LOCKED = 7
EXIT_NO_STORE = 8


class MemsyncError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class StoreMoved(MemsyncError):
    """The store this caller captured is no longer this machine's store, or a move is unfinished. Safe to retry."""

    def __init__(self, message: str):
        super().__init__(EXIT_LOCKED, message)
