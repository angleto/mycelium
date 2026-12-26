from __future__ import annotations


def __getattr__(name: str) -> str:
    """``__version__``, read when it is asked for. Finding it takes the
    metadata of the installed packages, 70 ms of processor to import, and
    ``mycelium-hook`` imports this package at every tool call to say no
    version at all."""
    if name != "__version__":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib.metadata import PackageNotFoundError, version

    try:
        found = version("mycelium-cli")
    except PackageNotFoundError:
        found = "0.0.0+dev"
    globals()[name] = found
    return found
