"""Generic email machinery: config, auth, Gmail I/O, parsing, session state.

Feature modules (agents/*) build on this package and never touch Gmail or
parsing internals directly.
"""