"""Private, add-only two-way music sync provider for Music Assistant."""


async def setup(mass, manifest, config):
    """Load only within Music Assistant's own provider lifecycle."""
    from .plugin import MusicSync

    return MusicSync(mass, manifest, config, set())
