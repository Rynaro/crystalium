"""Exact wire-name comparisons. Never rewrite the sender or stored evidence."""

ALIASES = {"atlas": "locke", "idg": "orran", "forge": "ignis", "vigil": "nashu"}
_OTHER = {**ALIASES, **{new: old for old, new in ALIASES.items()}}


def actor(name: str | None) -> str | None:
    """A witness has one identity under either spelling."""
    return ALIASES.get(name, name) if name else name


def actor_keys(name: str | None) -> tuple[str | None, str | None]:
    """Fixed-size bind parameters for exact audience checks, including null."""
    return name, _OTHER.get(name, name) if name else name


def project_keys(project: str | None) -> tuple[str | None, str | None]:
    """Only the reserved threadless ECL fallback names have an alias."""
    if project and project.startswith("eidolon:"):
        other = _OTHER.get(project.removeprefix("eidolon:"))
        if other:
            return project, f"eidolon:{other}"
    return project, project
