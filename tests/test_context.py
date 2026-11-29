import hy.macros
from hy.compiler import HyASTCompiler
from hy.macros import macro
from hy.models import Integer
from hy.reader import read
from hy.reader.hy_reader import HyReader

from hy_coverage.context import expansion_active, install_hooks


seen = []


@macro("coverage-expansion-probe")
def expansion_probe():
    seen.append(("macro", expansion_active()))
    helper()
    return Integer(1)


def helper():
    seen.append(("helper", expansion_active()))


@macro("coverage-expansion-inner")
def expansion_inner():
    seen.append(("inner", expansion_active()))
    return Integer(2)


@macro("coverage-expansion-outer")
def expansion_outer():
    seen.append(("outer", expansion_active()))
    return hy.macros.macroexpand(read("(coverage-expansion-inner)"), __name__, HyASTCompiler(__name__))

def test_install_hooks_marks_macro_and_helper():
    install_hooks()
    seen.clear()
    result = hy.macros.macroexpand(read("(coverage-expansion-probe)"), __name__, HyASTCompiler(__name__))
    assert seen == [("macro", True), ("helper", True)]
    assert expansion_active() is False


def test_nested_macro_expansion_restores_context():
    install_hooks()
    seen.clear()
    result = hy.macros.macroexpand(read("(coverage-expansion-outer)"), __name__, HyASTCompiler(__name__))
    assert seen == [("outer", True), ("inner", True)]
    assert expansion_active() is False


def test_reader_macro_is_marked():
    install_hooks()
    seen.clear()

    def reader_probe(reader, key):
        seen.append(("reader", expansion_active()))
        return Integer(3)

    reader = HyReader()
    reader.reader_macros["coverage-probe"] = reader_probe
    assert read("#coverage-probe", reader=reader) == Integer(3)
    assert seen == [("reader", True)]
    assert expansion_active() is False
