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
# RERAISE 是异常表的清理跳板, 不是源语句; 当返回算子会给 except 体声明一条
# 「向函数外出」的弧, 而 coverage 永不记为走过, 分支行因此恒缺一条。
_RETURN_OPS = frozenset({"RAISE_VARARGS", "RETURN_CONST", "RETURN_VALUE"})
_SKIPPED_OPS = frozenset({"RESUME", "RETURN_GENERATOR", "RERAISE"})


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
            observed, _ = _observed(self.data_file, self.filename)
            compile_lines, compile_arcs = _observed(
                self.data_file, self.filename + COMPILE_TIME_SUFFIX
            )
            compile_only = (compile_lines | compile_time_lines) - observed
            lines = executable_lines - compile_only
            # 同一行可能既在运行期又在展开期执行 (defreader 的进出弧只在展开期发生),
            # 弧取两侧之并, 否则那一行恒缺一条实际走到的分支。
            arcs = {
                arc
                for arc in arcs | compile_arcs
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


def _observed(data_file, key):
    """键下的已执行行与已执行弧 — 无数据文件即两者皆空"""
    try:
        data = CoverageData(data_file, read_only=True)
        data.read()
        return set(data.lines(key) or ()), set(data.arcs(key) or ())
    except (DataError, OSError):
        return set(), set()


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
    # 出入函数的弧用 -co_firstlineno 作伪行号, 这是 coverage 的 tracer 写进数据文件
    # 的约定 (实测弧形如 (-44, 44) 与 (44, -44))。
    exit_line = -code.co_firstlineno
    instructions = list(dis.get_instructions(code))
    index_of = {instruction.offset: index for index, instruction in enumerate(instructions)}
    # co_lines() 给每条指令的精确行区间; 异常表跳板与清理代码没有行, 归 None。
    # findlinestarts 只有行起点, 按「最后一个不大于该偏移的起点」推行会把无行指令
    # 错归到上一行, 于是造出 (try 行, except 体行) 这种实际走不到的弧。
    span = {}
    for start, end, line in code.co_lines():
        span.update({offset: line for offset in range(start, end)})
    own = [span.get(instruction.offset) for instruction in instructions]
    known = [
        line if line is not None and 0 < line and line in lines else None
        for line in own
    ]
    # reach[i]: 第 i 条指令所属行; 落在无行区段时取其后第一条有行的指令
    reach = [None] * len(known)
    for index in reversed(range(len(known))):
        after = reach[index + 1] if index + 1 < len(known) else None
        reach[index] = known[index] or after

    def line_at(index):
        return reach[index] if 0 <= index < len(instructions) else None

    arcs = set()
    if line_at(0) is not None:
        arcs.add((exit_line, line_at(0)))
    for index, instruction in enumerate(instructions):
        current = line_at(index) if own[index] is not None else None
        if current is None or instruction.opname in _SKIPPED_OPS:
            continue
        if instruction.opname in _RETURN_OPS:
            arcs.add((current, exit_line))
            continue
        if instruction.opcode in dis.hasjabs or instruction.opcode in dis.hasjrel:
            target = line_at(index_of[instruction.argval])
            if target is not None and target != current:
                arcs.add((current, target))
            if instruction.opname in _UNCONDITIONAL_JUMPS:
                continue
        following = line_at(index + 1)
        if following is not None and following != current:
            arcs.add((current, following))
    return arcs


def _walk_code(code):
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _walk_code(constant)
