"""A reader connection for tests of bench.writepath's reader processes: importable by name, so a spawned process can make one.
It answers every query with no rows and counts what it ran; `dying` makes a process that exits without a word."""

import os


class Conn:
    def __init__(self, name: str):
        self.name, self.ran = name, 0

    def execute(self, sql, args=None):
        self.ran += 1
        return self

    def fetchall(self):
        return []

    def close(self):
        pass


def connect(name: str) -> Conn:
    return Conn(name)


def dying(name: str) -> Conn:
    os._exit(3)
