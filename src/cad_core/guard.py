"""Which CADCraft commands touch files. cad-eye never lets the AI run them (it only reads
drawings); cad-hand writes a drawing only through its own commit, and opens drawings with its
own open."""

from __future__ import annotations

FORBIDDEN_COMMANDS = ("save", "qsave", "saveas", "wblock", "export", "exportpdf", "plot", "publish",
                      "share", "close", "closeall", "open", "new", "xattach", "attach", "import",
                      "xopen", "bsave", "bsaveas", "appload", "lisp", "script", "drawingrecovery",
                      "recover", "compareexport", "tableexport", "plottermanager", "-plottermanager",
                      "options", "stylesmanager", "layout.saveas", "pdfbook", "refclose", "aliasedit",
                      "reinit",
                      # CADCraft 0.21: they read files or folders, or keep a list of them in settings
                      "imageattach", "pdfimport", "blocklibimport", "blocklibrary", "blocklibraries",
                      "wblockpick", "datalink", "datalinkupdate")
# commands that read or write a file only when given one of these parameters (with any value, or
# one of these values)
FILES_WITH: dict[str, list[tuple[str, tuple[str, ...] | None]]] = {
    "layout": [("option", ("saveas",))], "dataextraction": [("file", None)], "eattext": [("file", None)],
    "insert": [("file", None)], "minsert": [("file", None)], "linetype": [("file", None)],
    "hatch.patterns": [("file", None)], "hatch": [("patternFile", None)],
    "xref": [("option", ("attach", "overlay", "path"))], "compare": [("path", None)],
}
# commands that change which drawing the session works on, or hand out the whole of it: both
# servers keep one drawing open and read or write it only their own way
SESSION_COMMANDS = ("document.switch", "document.bytes", "pasteorig")
AUTOSAVE_VARS = ("SAVETIME", "SAVEFILEPATH")  # switched off on open, and kept off


def aliases(commands: list[dict]) -> dict[str, str]:
    """Command name or alias (lower case) -> the command id it stands for, from list_commands."""
    out: dict[str, str] = {}
    for c in commands:
        cid = c["id"].lower()
        for name in [c["id"], *c.get("aliases", [])]:
            out.setdefault(name.lower(), cid)
    return out


def file_access(command: str, cid: str, params: dict) -> str | None:
    """Why running command (cid: the id it stands for) with params would open, read or write a
    file, or switch autosave on; None when it would not."""
    names = {cid, cid.lstrip("-_."), command.lower().lstrip("-_.")}
    if names & set(FORBIDDEN_COMMANDS):
        return f"'{command}' opens, reads or writes files."
    if names & set(SESSION_COMMANDS):
        return f"'{command}' switches to, or hands out, a whole drawing."
    for key, values in FILES_WITH.get(cid.lstrip("-_."), []):
        if params.get(key) and (values is None or str(params[key]).lower() in values):
            return f"'{command}' with {key} would read or write a file."
    if cid == "setvar" and str(params.get("name", "")).upper() in AUTOSAVE_VARS:
        return "Autosave stays off."
    return None
