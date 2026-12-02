"""chat: messages and groups on Coulomb (the "Matrix-like" side; microblog
is the "Twitter-like" one). See `chat.app`."""

from .app import MESSAGE, Chat

__all__ = ["MESSAGE", "Chat", "attach"]


def attach(app) -> Chat:
    """Chat for a microblog App, read as part of its sync and publish."""
    chat = Chat(app.repo, app, app.fetcher)
    app.add(chat)
    return chat
