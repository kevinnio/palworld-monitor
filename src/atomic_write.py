"""Replace an app-owned state file whole: temp file in its own folder, then rename.

App-owned state is never written in place. `os.replace` inside one directory
swaps the whole file in a single step, so a process stopped mid-write leaves
the previous file, not a truncated file the next start reads as corrupt, and a
failed write leaves no temp file behind.

Every writer of app-owned state goes through here: the roster in
`src/player_manager.py` and the server's banlist in `src/banlist_manager.py`.
Two things stay with the caller because they are the caller's own contract:
creating the target's directory, and what to report - the ban owner reads the
file back and restores its previous content when that check fails, the roster
logs a failure and keeps the file it wrote last.
"""

from typing import Any, Callable, Iterable
import contextlib
import json
import os
import tempfile


def target_directory(path: str) -> str:
    """The folder a replacement of ``path`` is written in: the target's own.

    A temp file and its target must share a directory for `os.replace` to be a
    rename. Callers use this to create that directory before writing.
    """
    return os.path.dirname(os.path.abspath(path))


def replace_text(
    path: str,
    lines: Iterable[str],
    *,
    prefix: str = "tmp",
    suffix: str = "",
) -> None:
    """Replace ``path`` with the exact text of ``lines``.

    Args:
        path: State file to replace. Its directory must already exist: a caller
            creates it and reports a failure in its own terms.
        lines: Exact lines to write. Nothing is added between them.
        prefix: Prefix of the temp file's name. ``tempfile``'s own default is
            what the banlist has always used.
        suffix: Suffix of the temp file's name. A caller passes a deliberate
            name shape when the folder is read by something that ignores it:
            the roster writes ``.players.json.<random>.tmp`` next to a
            save-game scanner.

    Raises:
        Any failure of the write or of the rename, after the temp file has been
        removed. The target is left exactly as it was in every such case.
    """
    _replace_whole(path, prefix, suffix, lambda file: file.writelines(lines))


def replace_json(
    path: str,
    payload: Any,
    *,
    prefix: str = "tmp",
    suffix: str = "",
) -> None:
    """Replace ``path`` with ``payload`` serialized as one whole JSON document.

    Args are as for `replace_text`. A document that fails to serialize is a
    failed write: the target keeps the document it already held.
    """
    _replace_whole(
        path,
        prefix,
        suffix,
        lambda file: json.dump(payload, file, indent=2, ensure_ascii=False),
    )


def _replace_whole(
    path: str,
    prefix: str,
    suffix: str,
    write_content: Callable[[Any], None],
) -> None:
    """Write the whole content through a temp file in the target's folder, rename.

    The rename happens only after a complete write. The temp file is removed
    whatever ends the attempt - a failed write, a failed rename, or a process
    stopped in the middle of the write - so a failure leaves one file, the one
    the next reader opens.
    """
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_directory(path),
            prefix=prefix,
            suffix=suffix,
            delete=False,
        ) as file:
            temp_path = file.name
            write_content(file)

        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
