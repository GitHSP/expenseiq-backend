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


_facts = ContextVar("read_facts", default=None)


@contextmanager
def reading_facts():
    """One screen's answer runs several forecasts. Things none of them change, even in
    memory (statements, interest rates, what's still to come off the debts), are read once
    for all of them with fact(). As above, nothing may be saved inside the block."""
    if _facts.get() is not None:
        yield
        return
    token = _facts.set({})
    try:
        yield
    finally:
        _facts.reset(token)


def fact(key, read):
    facts = _facts.get()
    if facts is None:
        return once(key, read)
    if key not in facts:
        facts[key] = read()
    return facts[key]


def looking_ahead():
    return _memo.get() is not None


def once(key, read):
    memo = _memo.get()
    if memo is None:
        return read()
    if key not in memo:
        memo[key] = read()
    return memo[key]
