"""Revisit recent dates at decreasing frequency. Cache reads only within one cycle."""

from datetime import timedelta
from functools import lru_cache


def cadence(age):
    if age == 0:
        return timedelta(minutes=25)
    if age == 1:
        return timedelta(minutes=150)
    if age <= 7:
        return timedelta(days=1)
    return timedelta(days=7)


class Cycle:
    def __init__(self, client):
        self.client = client
        self.cached = lru_cache(maxsize=96)(self._call)

    def _call(self, name, args, kwargs):
        return getattr(self.client, name)(*args, **dict(kwargs))

    def __getattr__(self, name):
        method = getattr(self.client, name)
        if not name.startswith("get_") or not callable(method):
            return method

        def read(*args, **kwargs):
            key = name, args, tuple(sorted(kwargs.items()))
            try:
                hash(key)
            except TypeError:
                return method(*args, **kwargs)
            return self.cached(*key)

        return read
