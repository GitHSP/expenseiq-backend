"""
Planning many months ahead asks the database the same things every month (the
bills, cards, statements, targets). Inside reading_once() each is read once and
kept until the block ends; outside it, once() just reads. Only for looking ahead:
nothing may be saved inside the block.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_memo = ContextVar("read_once", default=None)


@contextmanager
def reading_once():
    if _memo.get() is not None:              # already inside one
        yield
        return
    token = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(token)


@contextmanager
def reading_afresh():
    """A block of its own inside another: planning changes the debts it read (in memory),
    so a second look ahead must not share them with the one it's called from."""
    token = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(token)


def looking_ahead():
    return _memo.get() is not None


def once(key, read):
    memo = _memo.get()
    if memo is None:
        return read()
    if key not in memo:
        memo[key] = read()
    return memo[key]
