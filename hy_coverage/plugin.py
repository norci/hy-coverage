"""coverage.py plugin for Hy source files."""

import collections
import dis
import os
import sys
import types
import uuid

from coverage import Coverage, CoverageData
from coverage.exceptions import DataError, NotPython
from coverage.plugin import CoveragePlugin, FileReporter, FileTracer
from hy import read_many
from hy.compiler import hy_compile

from .context import expansion_active, install_hooks

# 展开期执行的行记在另一个键下, 不用 dynamic context: 切 context 会立刻写盘, 而
# 并行跑测试时各进程启动都按通配删数据文件, 先启动者手持已删文件的连接, 写盘便
# 撞空库。
COMPILE_TIME_SUFFIX = "::compile-time"

_UNCONDITIONAL_JUMPS = frozenset(
    {
        "JUMP_ABSOLUTE",
        "JUMP_BACKWARD",
        "JUMP_BACKWARD_NO_INTERRUPT",
        "JUMP_FORWARD",
    }
)
_RETURN_OPS = frozenset({"RAISE_VARARGS", "RERAISE", "RETURN_CONST", "RETURN_VALUE"})
_SKIPPED_OPS = frozenset({"RESUME", "RETURN_GENERATOR"})


def _split_compile_time(filename):
    if filename.endswith(COMPILE_TIME_SUFFIX):
        return filename[: -len(COMPILE_TIME_SUFFIX)], True
    return filename, False


class HyFileTracer(FileTracer):
    def __init__(self, filename):
        self.filename = filename
        self._measured = None

    def source_filename(self):
        return self.filename

    def has_dynamic_source_filename(self):
        return True

    def dynamic_source_filename(self, filename, frame):
        # 报了动态名, coverage 就跳过 include / source / omit 等全部判定, 这里按
        # InOrOut 的判据补问一遍, 不在插件里重建第二份; 返回 None 即要求这个帧不测。
        # 结论按文件缓存: coverage 的 should_trace 结果本就按文件名缓存在
        # ctracer 的 should_trace_cache 里, 而这个函数每进一个函数帧就被问一次。
        if self._measured is None:
            inorout = getattr(Coverage.current(), "_inorout", None)
            if inorout is not None:
                self._measured = not inorout.check_include_omit_etc(
                    self.filename, frame
                )
        if self._measured is False:
            return None
        return (
            self.filename + COMPILE_TIME_SUFFIX if expansion_active() else self.filename
        )


class HyFileReporter(FileReporter):
    def __init__(self, filename, data_file):
        super().__init__(filename)
        self.data_file = data_file
        self._measurement = None

    def _measure(self):
        if self._measurement is None:
            source = self.source()
            executable_lines, compile_time_lines, arcs = _forced_measurement(
                self.filename, source
            )
            observed = _observed_lines(self.data_file, self.filename)
            compile_only = (
                _observed_lines(self.data_file, self.filename + COMPILE_TIME_SUFFIX)
                | compile_time_lines
            ) - observed
            lines = executable_lines - compile_only
            arcs = {
                arc
                for arc in arcs
                if (arc[0] < 0 or arc[0] in lines) and (arc[1] < 0 or arc[1] in lines)
            }
            self._measurement = lines, arcs
        return self._measurement

    def lines(self):
        return self._measure()[0]

    def arcs(self):
        return self._measure()[1]

    def exit_counts(self):
        counts = collections.Counter()
        for start, _ in self.arcs():
            if start > 0:
                counts[start] += 1
        return dict(counts)


class HyCoveragePlugin(CoveragePlugin):
    def __init__(self):
        self.data_file = ".coverage"

    def configure(self, config):
        data_file = config.get_option("run:data_file")
        if data_file:
            self.data_file = os.path.abspath(data_file)

    def file_tracer(self, filename):
        if filename.endswith(".hy"):
            return HyFileTracer(filename)
        return None

    def file_reporter(self, filename):
        base, compile_time = _split_compile_time(filename)
        if compile_time:
            return CompileTimeReporter(filename)
        return HyFileReporter(base, self.data_file)


class CompileTimeReporter(FileReporter):
    """编译期键下的记录 — 不进报告, 只供常规键算出哪些行只跑在编译期。"""

    def lines(self):
        raise NotPython(f"{self.filename} 只跑在宏展开期")

    def should_be_python(self):
        return False


def coverage_init(reg, options):
    install_hooks()
    plugin = HyCoveragePlugin()
    reg.add_configurer(plugin)
    reg.add_file_tracer(plugin)


def _observed_lines(data_file, key):
    try:
        data = CoverageData(data_file, read_only=True)
        data.read()
        lines = data.lines(key)
    except (DataError, OSError):
        return set()
    return set(lines or ())


def _forced_measurement(filename, source):
    compile_time_lines = set()
    forced_lines = set()
    module_name = "_hy_coverage_" + uuid.uuid4().hex
    module = types.ModuleType(module_name)
    module.__file__ = filename

    def trace(frame, event, arg):
        if event == "line" and frame.f_code.co_filename == filename:
            forced_lines.add(frame.f_lineno)
            if expansion_active():
                compile_time_lines.add(frame.f_lineno)
        return trace

    previous_module = sys.modules.get(module_name)
    sys.modules[module_name] = module
    previous_trace = sys.gettrace()
    sys.settrace(trace)
    try:
        try:
            tree = read_many(source, filename=filename)
            ast_tree = hy_compile(
                tree, module, filename=filename, source=source, import_stdlib=True
            )
        finally:
            sys.settrace(previous_trace)
        code = compile(ast_tree, filename, "exec")
    finally:
        if previous_module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous_module

    line_count = len(source.splitlines())
    forced_lines = {line for line in forced_lines if 0 < line <= line_count}
    compile_time_lines &= forced_lines
    for code_object in _walk_code(code):
        forced_lines.update(
            line
            for _, line in dis.findlinestarts(code_object)
            if line is not None and 0 < line <= line_count
        )
    arcs = set()
    for code_object in _walk_code(code):
        arcs.update(_code_arcs(code_object, forced_lines))
    return forced_lines, compile_time_lines, arcs


def _code_arcs(code, lines):
    line_starts = sorted(
        (start, line) for start, line in dis.findlinestarts(code) if line is not None
    )
    instructions = list(dis.get_instructions(code))
    # 出入函数的弧用 -co_firstlineno 作伪行号, 这是 coverage 的 tracer 写进数据文件
    # 的约定 (实测弧形如 (-44, 44) 与 (44, -44))。
    exit_line = -code.co_firstlineno

    def line_at(offset):
        line = None
        for start, candidate in line_starts:
            if start > offset:
                break
            if candidate is not None:
                line = candidate
        return line

    arcs = set()
    first_line = None
    for instruction in instructions:
        if instruction.opname in _SKIPPED_OPS:
            continue
        line = line_at(instruction.offset)
        if line is not None and line > 0 and line in lines:
            first_line = line
            break
    if first_line is not None:
        arcs.add((exit_line, first_line))

    for index, instruction in enumerate(instructions):
        if instruction.opname in _SKIPPED_OPS:
            continue
        current = line_at(instruction.offset)
        if current is None or current <= 0 or current not in lines:
            continue
        next_instruction = (
            instructions[index + 1] if index + 1 < len(instructions) else None
        )
        next_line = line_at(next_instruction.offset) if next_instruction else None
        if instruction.opname in _RETURN_OPS:
            arcs.add((current, exit_line))
            continue
        if instruction.opcode in dis.hasjabs or instruction.opcode in dis.hasjrel:
            target = line_at(instruction.argval)
            if (
                target is not None
                and target > 0
                and target in lines
                and target != current
            ):
                arcs.add((current, target))
            if (
                instruction.opname not in _UNCONDITIONAL_JUMPS
                and next_instruction is not None
                and next_line is not None
                and next_line > 0
                and next_line in lines
                and next_line != current
            ):
                arcs.add((current, next_line))
            continue
        if (
            next_instruction is not None
            and next_line is not None
            and next_line > 0
            and next_line in lines
            and next_line != current
        ):
            arcs.add((current, next_line))
    return arcs


def _walk_code(code):
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _walk_code(constant)
