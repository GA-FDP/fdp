"""fdp's data verbs: sync git + DVC data with a device's CMF store, and share."""


class CmfError(Exception):
    """A user-facing failure; the CLI prints it and exits 1."""
