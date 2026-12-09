"""chat: messages and groups on Coulomb (the "Matrix-like" side; microblog
is the "Twitter-like" one). See `chat.app`."""

from .app import MESSAGE, Chat

__all__ = ["MESSAGE", "Chat", "attach"]


def attach(app) -> Chat:
    """Chat, attached to an identity's app (`coulomb.app.App`; a part of one
    -- the microblog -- names its app), read as part of its sync and publish."""
    host = getattr(app, "host", app)
    return host.add(Chat(host))
