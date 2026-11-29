"""Compile-time tracking hooks for Hy coverage."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_expansion_active = ContextVar("hy_coverage_expansion_active", default=False)
_hooks_installed = False


def expansion_active():
    """Return whether the current context is executing a macro expansion."""
    return _expansion_active.get()


@contextmanager
def expansion_context():
    token = _expansion_active.set(True)
    try:
        yield
    finally:
        _expansion_active.reset(token)


def _wrap(function):
    if getattr(function, "_hy_coverage_wrapped", False):
        return function

    @wraps(function)
    def wrapped(*args, **kwargs):
        with expansion_context():
            return function(*args, **kwargs)

    wrapped._hy_coverage_wrapped = True
    return wrapped


def install_hooks():
    """Wrap Hy expansion entry points without changing Hy itself."""
    global _hooks_installed
    if _hooks_installed:
        return

    import hy.compiler
    import hy.macros
    import hy.reader.hy_reader as hy_reader

    hy.macros.macroexpand = _wrap(hy.macros.macroexpand)
    hy.compiler.macroexpand = _wrap(hy.compiler.macroexpand)

    hy_reader.HyReader.tag_dispatch = _wrap(hy_reader.HyReader.tag_dispatch)
    hy_reader.HyReader.DEFAULT_TABLE["#"] = hy_reader.HyReader.tag_dispatch

    _hooks_installed = True
