# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.

"""MDSplus tree search paths in the form the mdsip-pelican plugin serves.

MDSplus splits a search-path entry at its first `::` and hands the part before
it to ConnectToMds, so `pelican://host:port::/a|/b` loads libMdsIpPELICAN once
and gives it every alternative. The plugin learns which alternative holds each
tree; separate `;` entries would instead be walked by MDSplus in a fixed order.
"""

_SCHEME = "pelican://"


def _pelican_parts(entry):
    """(server, [paths]) for a pelican:// entry in either form, else None."""
    if not entry.startswith(_SCHEME):
        return None
    if "::" in entry:
        server, rest = entry.split("::", 1)
        return server, [p for p in rest.split("|") if p]
    host, _, path = entry[len(_SCHEME):].partition("/")
    return _SCHEME + host, ["/" + path]


def mds_tree_path(entries, delim=";"):
    """Join tree-path entries, merging consecutive pelican:// entries for the
    same server into one `server::path|path` entry.

    `entries` is a list or a `delim`-joined string, and may already contain
    merged entries, so the result can be passed back in. Entries of any other
    form (local paths, fdp://, root://) pass through unchanged and keep their
    place in the order.
    """
    if isinstance(entries, str):
        entries = entries.split(delim)
    groups = []
    for entry in (e.strip() for e in entries):
        if not entry:
            continue
        parts = _pelican_parts(entry)
        if parts is None:
            groups.append((None, entry))
        elif groups and groups[-1][0] == parts[0]:
            groups[-1][1].extend(parts[1])
        else:
            groups.append((parts[0], list(parts[1])))
    return delim.join(
        value if server is None else f"{server}::{'|'.join(value)}"
        for server, value in groups)
