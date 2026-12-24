"""Cone-of-influence analysis over a synthesisable Verilog-2001 subset.

The whole of ctbench's reference verdict rests on one question: *does the fan-in
cone of the completion signal contain a secret operand bit?*

A design is constant-time with respect to an observation signal when the value of
that signal at every cycle is a function of non-secret state alone.  A sound and
cheap over-approximation is the syntactic fan-in cone: if no secret input reaches
the observation signal through any assignment or through any condition guarding an
assignment, the signal cannot depend on a secret.  The cone over-approximates
*within the supported subset*, so a CONSTANT_TIME verdict is conservative there; a
LEAKY verdict names the reaching signals so a human can confirm it.

That qualifier is load-bearing, and getting it wrong is the one bug this analysis
cannot survive.  The cone is built by reading `assign` statements, net declarations
carrying an initialiser, and `always` blocks.  A dependency edge created by anything
else -- a submodule instantiation, a `for` loop, a `function`, a macro -- is simply
invisible to it.  An invisible edge does not produce a cautious answer; it produces an
*empty cone*, and an empty cone reads as CONSTANT_TIME.  A checker that reports "safe"
about a design it could not read is worse than no checker, so `parse` refuses outright.

The refusal has to come from what the parser *accepts*, not from a list of what it is
known to miss.  Version 1.1 searched for the statements it knew with regular expressions
and refused nine named constructs; anything on neither list was dropped in silence
(`always_ff`, `{a, b} = ...`, `wire u = 0, t = key;`, gate primitives, `t[key] <= 1`), and
leaky designs came back CONSTANT_TIME.  Now every token of the module has to be consumed
by a rule of `_Reader`, and a token no rule accepts raises `UnsupportedConstruct`.

Guard conditions are the part naive implementations miss.  In

    if (xr != yr) running <= 1'b0;

`running` does not syntactically receive `xr` or `yr`, but its value depends on both.
Every enclosing `if`/`case` condition is therefore an edge into every target assigned
beneath it, and so are the clock and asynchronous resets of an edge-triggered block.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple, NoReturn

# Verilog keywords and directives that must never be mistaken for signals.
_KEYWORDS = frozenset(["module", "endmodule", "input", "output", "inout", "wire", "reg", "integer", "parameter", "localparam", "assign", "always", "initial", "begin", "end", "if", "else", "case", "casez", "casex", "endcase", "default", "for", "while", "repeat", "posedge", "negedge", "or", "and", "not", "xor", "nand", "nor", "xnor", "buf", "bufif0", "bufif1", "notif0", "notif1", "function", "endfunction", "task", "endtask", "generate", "endgenerate", "genvar", "signed", "unsigned", "real", "time", "realtime", "event", "supply0", "supply1", "tri", "triand", "trior", "wand", "wor", "tri0", "tri1", "specify", "endspecify", "defparam", "disable", "force", "release", "fork", "join", "edge", "highz0", "highz1", "pulldown", "pullup", "rcmos", "rtran", "rtranif0", "rtranif1", "cmos", "nmos", "pmos", "rnmos", "rpmos", "tran", "tranif0", "tranif1", "vectored", "scalared", "small", "medium", "large", "strong0", "strong1", "weak0", "weak1"])

_IDENT = re.compile(r"\b([A-Za-z_][A-Za-z0-9_$]*)\b")
_SIZED_LITERAL = re.compile(r"\b\d+\s*'\s*[bBoOdDhH][0-9a-fA-FxXzZ_]+")
_BASED_LITERAL = re.compile(r"'\s*[bBoOdDhH][0-9a-fA-FxXzZ_]+")


class AnalysisRefused(ValueError):
    """Base for every condition under which no verdict may be returned."""


class UnsupportedConstruct(AnalysisRefused):
    """The source uses a construct the cone analysis cannot read.

    Raised rather than analysing the readable remainder: a construct this parser
    skips is a dependency edge that silently vanishes, and a missing edge makes a
    leaky design look constant-time.
    """

    def __init__(self, construct: str, line: int, snippet: str) -> None:
        self.construct, self.line, self.snippet = construct, line, snippet
        super().__init__(
            f"line {line}: {construct} is outside the supported Verilog subset "
            f"({snippet!r}). Dependencies created by it would be invisible to the "
            f"cone analysis, so no verdict is returned. "
            f"Flatten the design to a single module of assign/always statements, or "
            f"analyse the submodule directly with --module."
        )


class NoModuleFound(AnalysisRefused):
    """The source contains no `module ... endmodule` at all."""

    def __init__(self) -> None:
        super().__init__(
            "no module found: the source contains no 'module ... endmodule' block. "
            "Check the file is Verilog and is not empty or truncated."
        )


class ModuleNotFound(AnalysisRefused):
    """The named module is not in this file; the ones that are get listed."""

    def __init__(self, wanted: str, available: list[str]) -> None:
        self.wanted, self.available = wanted, available
        super().__init__(
            f"module {wanted!r} not found. This file defines: "
            f"{', '.join(available) or '(none)'}. "
            f"Pass --module with one of those, or omit --module to analyse the first."
        )


class AmbiguousModule(AnalysisRefused):
    """The file defines several modules and the caller did not say which one."""

    def __init__(self, available: list[str]) -> None:
        self.available = available
        super().__init__(
            f"this file defines {len(available)} modules: {', '.join(available)}. A verdict "
            f"about one of them says nothing about the others, so no verdict is returned. "
            f"Pass --module to choose one."
        )


class UnknownSecret(AnalysisRefused):
    """A declared secret is not a signal of this module, or none was declared."""

    def __init__(self, missing: list[str], module: str, inputs: list[str]) -> None:
        self.missing, self.module = missing, module
        what = (f"declared secret(s) {', '.join(map(repr, missing))} are not signals of "
                f"{module!r}" if missing else f"no secret was declared for {module!r}")
        super().__init__(
            f"{what}. A name that is not in the design can never be found in a cone, so a "
            f"misspelt secret would look constant-time. No verdict is returned. "
            f"Declared inputs: {', '.join(inputs[:20]) or '(none)'}."
        )


class UndrivenSignal(AnalysisRefused):
    """The cone reaches a signal that is neither an input nor driven by anything read."""

    def __init__(self, signals: list[str], observation: str, module: str) -> None:
        self.signals, self.observation, self.module = signals, observation, module
        super().__init__(
            f"{observation!r} in {module!r} depends on {', '.join(map(repr, signals[:5]))}, "
            f"which nothing in the parsed source drives and which is not an input or a "
            f"parameter. What drives it was not read, so no verdict is returned."
        )


class UnknownObservation(AnalysisRefused):
    """The named observation is not a signal of this module at all."""

    def __init__(self, observation: str, module: str, outputs: list[str]) -> None:
        self.observation, self.module = observation, module
        super().__init__(
            f"observation {observation!r} is not declared or driven in {module!r}. "
            f"Declared outputs: {', '.join(outputs) or '(none)'}. "
            f"Pass --observation with one of those, or --module to select a different module."
        )


class UndrivenObservation(AnalysisRefused):
    """The observation exists but nothing in the parsed subset drives it."""

    def __init__(self, observation: str, module: str) -> None:
        self.observation, self.module = observation, module
        super().__init__(
            f"observation {observation!r} is declared in {module!r} but nothing in the "
            f"parsed source drives it, so its fan-in cone is empty. An empty cone would "
            f"report CONSTANT_TIME without having checked anything, so no verdict is "
            f"returned. Check the signal name, or supply the source that drives it."
        )


# Constructs that create dependency edges this parser cannot follow.  Each is a
# refusal, not a warning: see the module docstring for why partial analysis of a
# design containing one is unsound rather than merely incomplete.
#
# The third element is a *required literal*: a plain substring that must appear in
# the source for the pattern to have any chance of matching.  `None` means the
# pattern is scanned unconditionally.
#
# The literal is a pure optimisation and it is safe by construction, because every
# pattern here is an anchored keyword -- `\bfor\b` cannot match text that does not
# contain "for".  It matters because Python's `re` scans a word boundary character
# by character, so each of these costs ~10 ms on a 1.5 MB source whether or not the
# keyword is present, while `"for" in src` is a memchr-backed scan roughly 15x
# faster.  Ordinary RTL contains none of these keywords, so the common case skips
# almost every regex.  Measured on a 50k-signal source: scanner 87 ms -> 25 ms.
#
# A file that genuinely does contain "for" pays the full price. This speeds up the
# clean case, not the worst case, and makes no difference to any verdict.
_UNSUPPORTED: tuple[tuple[str, re.Pattern[str], str | None], ...] = (
    # `sub u1 (.a(x))` -- the submodule body, and every edge through it, is unread.
    # No usable literal: this matches a shape, not a keyword.
    ("module instantiation",
     re.compile(r"(?m)^[ \t]*([A-Za-z_]\w*)[ \t]+(?:#\s*\([^)]*\)[ \t]*)?([A-Za-z_]\w*)[ \t]*\("),
     None),
    ("for loop", re.compile(r"\bfor\b\s*\("), "for"),
    ("generate block", re.compile(r"\bgenerate\b"), "generate"),
    ("function definition", re.compile(r"\bfunction\b"), "function"),
    ("task definition", re.compile(r"\btask\b"), "task"),
    ("while loop", re.compile(r"\bwhile\b"), "while"),
    ("repeat loop", re.compile(r"\brepeat\b"), "repeat"),
    ("forever loop", re.compile(r"\bforever\b"), "forever"),
    # A macro can hide an entire guard expression behind one token.
    ("preprocessor directive", re.compile(r"`(?!timescale\b)[A-Za-z_]\w*"), "`"),
)


def unsupported_constructs(src: str) -> list[tuple[str, int, str]]:
    """Every out-of-subset construct in `src`, as (construct, line, snippet).

    Runs on comment-stripped source: prose in a comment mentioning a `for` loop, or
    a Markdown backtick, must not be mistaken for the construct itself.
    """
    return _scan(strip_comments(src))


def _scan(stripped: str) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for name, pat, literal in _UNSUPPORTED:
        # Cheap substring gate before the expensive word-boundary scan. See the
        # comment on _UNSUPPORTED for why this cannot change a verdict.
        if literal is not None and literal not in stripped:
            continue
        for m in pat.finditer(stripped):
            # `always @(...)`, `if (...)` and friends have the IDENT IDENT '(' shape too.
            if name == "module instantiation" and (
                m.group(1) in _KEYWORDS or m.group(2) in _KEYWORDS
            ):
                continue
            line = stripped[: m.start()].count("\n") + 1
            found.append((name, line, m.group(0).strip()))
    return sorted(found, key=lambda f: f[1])


_COMMENT = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)


def strip_comments(src: str) -> str:
    """Blank out comments, keeping strings and line numbers.

    One left-to-right pass, because the two comment styles hide each other. Removing
    `/* */` first would let the `/*` in `// see /* below` swallow real code up to the
    next `*/`, and the dependencies in that code with it.
    """
    def blank(m: re.Match[str]) -> str:
        text = m.group()
        return text if text[0] == '"' else " " + "\n" * text.count("\n")

    return _COMMENT.sub(blank, src)


def identifiers(expr: str) -> set[str]:
    """Signal names in an expression, with literals and keywords removed."""
    expr = _SIZED_LITERAL.sub(" ", expr)
    expr = _BASED_LITERAL.sub(" ", expr)
    return {m.group(1) for m in _IDENT.finditer(expr) if m.group(1) not in _KEYWORDS}


@dataclass
class Module:
    name: str
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    # target signal -> set of signals it depends on (assignment RHS + guards)
    deps: dict[str, set[str]] = field(default_factory=dict)
    # every declared signal, and every parameter (which carries no dependency)
    signals: set[str] = field(default_factory=set)
    constants: set[str] = field(default_factory=set)
    # other names for the same wires, as {name: nodes of the graph}; netlists only
    aliases: dict[str, list[str]] = field(default_factory=dict)

    def add(self, target: str, sources: set[str]) -> None:
        self.deps.setdefault(target, set()).update(sources - {target})

    def cone(self, roots: list[str]) -> set[str]:
        """Transitive fan-in closure of `roots`, inclusive of the roots."""
        seen: set[str] = set()
        stack = [r for r in roots]
        while stack:
            s = stack.pop()
            if s in seen:
                continue
            seen.add(s)
            stack.extend(self.deps.get(s, ()))
        return seen


def parse(src: str, module_name: str | None = None) -> Module:
    """Parse one module of a synthesisable Verilog subset into a dependency graph.

    Every token of the chosen module has to be consumed by a rule in `_Reader`. A
    token no rule accepts raises `UnsupportedConstruct`; nothing is skipped.
    """
    text = strip_comments(src)
    for construct, line, snippet in _scan(text):
        if construct == "preprocessor directive":
            raise UnsupportedConstruct(construct, line, snippet)
    mods = _find_modules(_lex(text))
    if not mods:
        raise NoModuleFound()
    names = [name for name, _ in mods]
    if module_name is None:
        if len(mods) > 1:
            raise AmbiguousModule(names)
        module_name = names[0]
    if module_name not in names:
        raise ModuleNotFound(module_name, names)
    if names.count(module_name) > 1:
        raise AmbiguousModule(names)
    toks = dict(mods)[module_name]

    # A second look for the constructs that have a name, for the sake of the message.
    # The reader below would refuse them anyway, as "unexpected 'for'".
    first, last = toks[0], toks[-1]
    for construct, line, snippet in _scan(text[first.pos : last.pos]):
        raise UnsupportedConstruct(construct, line + first.line - 1, snippet)
    try:
        return _Reader(toks, module_name).module()
    except RecursionError:
        raise UnsupportedConstruct("nesting this deep", first.line, module_name) from None


class _Tok(NamedTuple):
    kind: str          # id, sys, num, str, op, end
    text: str
    pos: int
    line: int


_TOKEN = re.compile(
    r"""(?P<skip>\s+
        |\(\*(?!\s*\))[^;]*?\*\)                                  # (* attribute *)
        |`timescale\s+\d+\s*[munpf]?s\s*/\s*\d+\s*[munpf]?s\b)
      |(?P<str>"(?:\\.|[^"\\\n])*")
      |(?P<num>(?:\d[\d_]*\s*)?'[sS]?(?:[bB]\s*[01xXzZ?_]+|[oO]\s*[0-7xXzZ?_]+
                 |[dD]\s*(?:\d[\d_]*|[xXzZ?])|[hH]\s*[\da-fA-FxXzZ?_]+)
        |'[01xXzZ](?![\w$])|\d[\d_]*(?:\.\d[\d_]*)?)
      |(?P<id>[A-Za-z_][\w$]*)
      |(?P<sys>\$[A-Za-z_][\w$]*)
      |(?P<op><<<=|>>>=|<<<|>>>|===|!==|==\?|!=\?|<<=|>>=|[-+*/%&|^]=|\+\+|--|\*\*|<=|>=|==|!=
        |&&|\|\||<<|>>|~&|~\||~\^|\^~|\+:|-:|->|::|'\{|'\(|[-+*/%&|^~!<>=?:;,.()\[\]{}@\#])
    """,
    re.VERBOSE | re.ASCII | re.DOTALL,
)

# SystemVerilog words that would otherwise be taken for signal names.
_SV_KEYWORDS = frozenset([
    "alias", "always_comb", "always_ff", "always_latch", "assert", "assume", "automatic", "bit",
    "break", "byte", "chandle", "checker", "class", "clocking", "const", "constraint",
    "continue", "cover", "covergroup", "deassign", "do", "endclass", "endclocking",
    "endfunction", "endinterface", "endpackage", "endprimitive", "endprogram", "endproperty",
    "endsequence", "enum", "export", "extends", "extern", "final", "foreach", "forever",
    "forkjoin", "iff", "import", "inside", "int", "interface", "join_any", "join_none",
    "localparam", "logic", "longint", "macromodule", "modport", "new", "null", "package",
    "packed", "primitive", "priority", "program", "property", "pure", "rand", "randc", "ref",
    "return", "sequence", "shortint", "shortreal", "static", "string", "struct", "super",
    "tagged", "this", "trireg", "type", "typedef", "union", "unique", "unique0", "uwire", "var",
    "virtual", "void", "wait",
])
_RESERVED = _KEYWORDS | _SV_KEYWORDS

_NETS = frozenset(["wire", "tri", "wand", "wor", "triand", "trior", "tri0", "tri1", "uwire",
                   "supply0", "supply1"])
_VARS = frozenset(["reg", "logic", "bit", "integer", "int", "byte", "shortint", "longint", "time"])
_GATES = frozenset(["and", "nand", "or", "nor", "xor", "xnor", "buf", "not"])
_PURE_FUNCTIONS = frozenset(["$signed", "$unsigned", "$clog2", "$bits"])
# Statements that print and drive nothing.
_PRINT_TASKS = frozenset(["$display", "$write", "$strobe", "$monitor", "$error", "$warning", "$info"])
_ASSIGN_OPS = frozenset(["=", "<=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=",
                         "<<<=", ">>>="])
_UNARY_OPS = frozenset(["+", "-", "!", "~", "&", "|", "^", "~&", "~|", "~^", "^~"])
_BINARY_OPS = frozenset(["<<<", ">>>", "===", "!==", "==?", "!=?", "**", "<=", ">=", "==", "!=",
                         "&&", "||", "<<", ">>", "*", "/", "%", "<", ">"])
_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _lex(text: str) -> list[_Tok]:
    toks: list[_Tok] = []
    pos, line, n = 0, 1, len(text)
    while pos < n:
        m = _TOKEN.match(text, pos)
        if not m:
            raise UnsupportedConstruct("this text", line, text[pos : pos + 24].split("\n")[0])
        if m.lastgroup != "skip":
            toks.append(_Tok(m.lastgroup, m.group(), pos, line))
        line += m.group().count("\n")
        pos = m.end()
    return toks


def _find_modules(toks: list[_Tok]) -> list[tuple[str, list[_Tok]]]:
    """Split the file into modules. Text that belongs to no module is a refusal."""
    out: list[tuple[str, list[_Tok]]] = []
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t.text == ";":
            i += 1
            continue
        if t.text != "module":
            if not any(x.text == "module" for x in toks):
                raise NoModuleFound()
            raise UnsupportedConstruct("text outside a module", t.line, t.text)
        end = next((j for j in range(i + 1, n) if toks[j].text in ("endmodule", "module")), None)
        if end is None:
            raise NoModuleFound()
        if toks[end].text == "module" or end < i + 2 or toks[i + 1].kind != "id":
            raise UnsupportedConstruct("module header", t.line, t.text)
        out.append((toks[i + 1].text, toks[i : end + 1]))
        i = end + 1
        if i + 1 < n and toks[i].text == ":":           # endmodule : name
            i += 2
    return out


@dataclass
class _Block:
    """What one procedural block reads and writes."""

    writes: list[tuple[str, set[str]]] = field(default_factory=list)
    # Signals read while they may still hold a value from an earlier activation.
    reads: set[str] = field(default_factory=set)


class _Reader:
    """Recursive-descent reader for one module. It accepts the subset and nothing else."""

    def __init__(self, toks: list[_Tok], name: str) -> None:
        self.toks, self.i = toks, 0
        self.mod = Module(name=name)
        self.const_ids: list[tuple[str, _Tok]] = []      # must turn out to be parameters
        self.level_blocks: list[tuple[_Block, set[str]]] = []

    # -- token helpers -----------------------------------------------------

    @property
    def tok(self) -> _Tok:
        return self.toks[min(self.i, len(self.toks) - 1)]

    def refuse(self, what: str | None = None) -> NoReturn:
        t = self.tok
        near = " ".join(x.text for x in self.toks[self.i : self.i + 6])
        raise UnsupportedConstruct(what or f"{t.text!r} at this point", t.line, near)

    def at(self, *texts: str) -> bool:
        return self.tok.kind in ("op", "id") and self.tok.text in texts

    def take(self, *texts: str) -> bool:
        if self.at(*texts):
            self.i += 1
            return True
        return False

    def need(self, text: str) -> None:
        if not self.take(text):
            self.refuse()

    def name(self) -> str:
        t = self.tok
        if t.kind != "id" or t.text in _RESERVED:
            self.refuse()
        self.i += 1
        return t.text

    # -- expressions -------------------------------------------------------

    def expr(self, *stops: str) -> set[str]:
        """Read up to one of `stops` at bracket depth 0; return every signal named.

        This does not build a tree. It checks that brackets balance and that operands and
        operators alternate, and collects all the names, which is what the cone needs.
        """
        ids: set[str] = set()
        stack: list[list] = [["", 0]]                    # [bracket, open '?' count]
        operand = False                                  # was the last token an operand?
        while True:
            t, top = self.tok, stack[-1]
            if len(stack) == 1 and t.kind == "op" and t.text in stops and not (
                t.text == ":" and top[1]
            ):
                break
            if t.kind in ("num", "str"):
                if operand:
                    self.refuse()
                operand = True
            elif t.kind == "sys":
                if operand or t.text not in _PURE_FUNCTIONS:
                    self.refuse(f"system function {t.text}")
                self.i += 1
                if not self.at("("):
                    self.refuse()
                stack.append(["(", 0])
            elif t.kind == "id":
                if operand or t.text in _RESERVED:
                    self.refuse()
                following = self.toks[self.i + 1].text
                if following == "(":
                    self.refuse("function call")
                if following in (".", "::"):
                    self.refuse("hierarchical name")
                ids.add(t.text)
                operand = True
            elif t.text in ("(", "{"):
                # `{4{x}}` is the one place an operand is followed by a bracket.
                if operand and not (t.text == "{" and top[0] == "{"):
                    self.refuse()
                stack.append([t.text, 0])
                operand = False
            elif t.text == "[":
                if not operand:
                    self.refuse()
                stack.append(["[", 0])
                operand = False
            elif t.text in (")", "]", "}"):
                if not operand or _CLOSE.get(top[0]) != t.text or top[1]:
                    self.refuse()
                stack.pop()
                operand = True
            elif t.text == "?":
                if not operand:
                    self.refuse()
                top[1] += 1
                operand = False
            elif t.text == ":" and operand and (top[1] or top[0] == "["):
                top[1] = max(top[1] - 1, 0)
                operand = False
            elif t.text in _UNARY_OPS or (
                operand and (t.text in _BINARY_OPS or (t.text in ("+:", "-:") and top[0] == "[")
                             or (t.text == "," and top[0] in ("{", "(")))
            ):
                operand = False
            else:
                self.refuse()
            self.i += 1
        if not operand or stack[0][1]:
            self.refuse()
        return ids

    def const_expr(self, *stops: str) -> None:
        """An expression that must not depend on any signal, such as a width or a delay."""
        t = self.tok
        self.const_ids.extend((n, t) for n in self.expr(*stops))

    def dims(self) -> None:
        while self.take("["):
            if not self.take("]"):
                self.const_expr("]", ":")
                if self.take(":"):
                    self.const_expr("]")
                self.need("]")

    def delay(self) -> None:
        """`#1`, `#D` or `#(expr)`. It shifts every edge by a constant and adds none."""
        if self.take("#"):
            if self.take("("):
                self.const_expr(")", ",")
                while self.take(","):
                    self.const_expr(")", ",")
                self.need(")")
            elif self.tok.kind == "num":
                self.i += 1
            else:
                t = self.tok
                self.const_ids.append((self.name(), t))

    def lvalue(self) -> tuple[list[tuple[str, bool]], set[str]]:
        """Return ([(target, whole signal?)], signals used as an index)."""
        if self.take("{"):
            targets, index = self.lvalue()
            while self.take(","):
                more, ix = self.lvalue()
                targets, index = targets + more, index | ix
            self.need("}")
            return targets, index
        name, index, whole = self.name(), set(), True
        while self.take("["):
            whole = False
            index |= self.expr("]", ":", "+:", "-:")
            if self.take(":", "+:", "-:"):
                index |= self.expr("]")
            self.need("]")
        if self.at(".", "::"):
            self.refuse("hierarchical name")
        return [(name, whole)], index

    # -- declarations ------------------------------------------------------

    def declare(self, direction: str, name: str) -> None:
        m = self.mod
        for want, names in (("input", m.inputs), ("output", m.outputs)):
            if direction in (want, "inout") and name not in names:
                names.append(name)
        m.signals.add(name)

    def data_type(self) -> bool:
        """Optional net type, variable type, sign and packed widths."""
        start = self.i
        net = self.tok.text in _NETS
        if net:
            self.i += 1
        if self.tok.text in _VARS:
            self.i += 1
        if self.at("signed", "unsigned"):
            self.i += 1
        self.dims()
        return self.i > start

    def declarators(self, direction: str = "", *, ports: bool = False) -> None:
        """`a, b [0:3], c = expr`. An initialiser is an assignment."""
        while True:
            name = self.name()
            self.dims()
            self.declare(direction, name)
            if self.take("="):
                self.mod.add(name, self.expr(",", ")" if ports else ";"))
            if not self.at(","):
                return
            if ports and self.toks[self.i + 1].text in _RESERVED | {"["}:
                return
            self.i += 1

    def parameters(self, *stops: str) -> None:
        while True:
            self.take("parameter", "localparam")
            if self.tok.text in _VARS or self.at("real"):
                self.i += 1
            self.take("signed", "unsigned")
            self.dims()
            name = self.name()
            self.mod.constants.add(name)
            self.need("=")
            self.const_expr(",", *stops)
            if not self.take(","):
                return

    def header(self) -> None:
        self.i = 2                                       # module NAME
        if self.take("#"):
            self.need("(")
            if not self.at(")"):
                self.parameters(")")
            self.need(")")
        if self.take("(") and not self.take(")"):
            if self.at("input", "output", "inout"):
                direction = ""
                while True:
                    if self.at("input", "output", "inout"):
                        direction = self.tok.text
                        self.i += 1
                    self.data_type()
                    self.declarators(direction, ports=True)
                    if not self.take(","):
                        break
            else:
                self.name()
                while self.take(","):
                    self.name()
            self.need(")")
        self.need(";")

    # -- module items ------------------------------------------------------

    def module(self) -> Module:
        self.header()
        while not self.at("endmodule"):
            self.item()
        for name, t in self.const_ids:
            if name not in self.mod.constants:
                raise UnsupportedConstruct(
                    f"{name!r} where only a constant can be read", t.line, name)
        for block, listed in self.level_blocks:
            # Leaving a signal out of the list, or reading a value the block itself left
            # behind, makes the result depend on *when* the block ran, and so on every
            # signal that can start it.
            carried = block.reads & {t for t, _ in block.writes}
            if carried or block.reads - listed - self.mod.constants:
                for target, _ in block.writes:
                    self.mod.add(target, listed)
        return self.mod

    def item(self) -> None:
        t = self.tok
        if self.take(";"):
            return
        if t.kind != "id":
            self.refuse()
        if t.text in ("input", "output", "inout"):
            self.i += 1
            self.data_type()
            self.declarators(t.text)
        elif t.text in _NETS or t.text in _VARS:
            self.data_type()
            self.declarators()
        elif t.text in ("parameter", "localparam"):
            self.parameters(";")
        elif t.text == "assign":
            self.i += 1
            self.delay()
            while True:
                targets, index = self.lvalue()
                self.need("=")
                sources = self.expr(",", ";") | index
                for name, _ in targets:
                    self.mod.add(name, sources)
                if not self.take(","):
                    break
        elif t.text in _GATES:
            self.gates()
        elif t.text in ("always", "always_ff", "always_comb", "always_latch", "initial"):
            self.process()
            return
        else:
            self.refuse("module instantiation" if t.text not in _RESERVED else None)
        self.need(";")

    def gates(self) -> None:
        """`and #1 g1 (out, a, b), (out2, c, d);` -- `buf` and `not` have the input last."""
        many_outputs = self.tok.text in ("buf", "not")
        self.i += 1
        self.delay()
        while True:
            if self.tok.kind == "id":
                self.name()
            self.need("(")
            terminals: list[tuple[int, set[str]]] = []
            while True:
                terminals.append((self.i, self.expr(",", ")")))
                if not self.take(","):
                    break
            self.need(")")
            end = self.i
            if len(terminals) < 2:
                self.refuse("gate with fewer than two terminals")
            outs = terminals[:-1] if many_outputs else terminals[:1]
            sources = set().union(*(ids for _, ids in terminals[len(outs):]))
            for start, _ in outs:
                self.i = start
                targets, index = self.lvalue()
                if not self.at(",", ")"):
                    self.refuse()
                for name, _ in targets:
                    self.mod.add(name, sources | index)
            self.i = end
            if not self.take(","):
                return

    # -- procedural code ---------------------------------------------------

    def process(self) -> None:
        kind = self.tok.text
        self.i += 1
        events: set[str] | None = None                   # None: every signal read
        edge = False
        if kind in ("always", "always_ff"):
            self.need("@")
            if not self.take("*"):
                self.need("(")
                if not self.take("*"):
                    events = set()
                    while True:
                        edge |= self.take("posedge", "negedge")
                        events |= self.event_expr()
                        if not self.take(",", "or"):
                            break
                self.need(")")
        block = _Block()
        self.statement(block, set(), set())
        if edge:
            # The clock and any asynchronous reset decide when the target changes.
            block.writes = [(t, s | events) for t, s in block.writes]
        elif kind != "initial":
            self.level_blocks.append((block, set(block.reads) if events is None else events))
        for target, sources in block.writes:
            self.mod.add(target, sources)

    def event_expr(self) -> set[str]:
        """One entry of a sensitivity list: a signal, optionally indexed."""
        targets, index = self.lvalue()
        return {name for name, _ in targets} | index

    def statement(self, b: _Block, guards: set[str], known: set[str]) -> set[str]:
        """Read one statement. `known` is what this activation has definitely assigned.

        Every enclosing `if` and `case` condition is in `guards` and becomes an edge into
        whatever is assigned beneath it. Returns `known` as it stands afterwards.
        """
        def reads(ids: set[str]) -> set[str]:
            b.reads |= ids - known
            return ids

        if self.take(";"):
            return known
        if self.take("begin"):
            if self.take(":"):
                self.name()
            while not self.take("end"):
                known = self.statement(b, guards, known)
            if self.take(":"):
                self.name()
            return known
        if self.at("unique", "unique0", "priority"):
            self.i += 1
            if not self.at("if", "case", "casez", "casex"):
                self.refuse()
        if self.take("if"):
            self.need("(")
            inner = guards | reads(self.expr(")"))
            self.need(")")
            then = self.statement(b, inner, known)
            other = self.statement(b, inner, known) if self.take("else") else known
            return then & other
        if self.take("case", "casez", "casex"):
            return self.case(b, guards, known, reads)
        if self.tok.kind == "sys" and self.tok.text in _PRINT_TASKS:
            self.i += 1
            if self.take("("):
                while not self.take(")"):
                    if not self.take(","):
                        self.expr(",", ")")
            self.need(";")
            return known
        if not (self.at("{") or self.tok.kind == "id"):
            self.refuse()
        targets, index = self.lvalue()
        if self.at("("):
            self.refuse("task call")
        op = self.tok.text
        if op not in _ASSIGN_OPS:
            self.refuse()
        self.i += 1
        self.delay()
        sources = reads(self.expr(";") | index) | guards
        if op not in ("=", "<="):
            reads({name for name, _ in targets})
        self.need(";")
        b.writes.extend((name, sources) for name, _ in targets)
        return known | {name for name, whole in targets if whole} if op == "=" else known

    def case(self, b: _Block, guards: set[str], known: set[str], reads) -> set[str]:
        self.need("(")
        inner = guards | reads(self.expr(")"))
        self.need(")")
        arms: list[set[str]] = []
        first = len(b.writes)
        labels: set[str] = set()
        complete = False
        while not self.take("endcase"):
            if self.take("default"):
                self.take(":")
                complete = True
            else:
                labels |= reads(self.expr(":", ","))
                while self.take(","):
                    labels |= reads(self.expr(":", ","))
                self.need(":")
            arms.append(self.statement(b, inner, known))
        # Which arm runs depends on every label, not only on its own.
        b.writes[first:] = [(t, s | labels) for t, s in b.writes[first:]]
        return set.intersection(*arms) if complete and arms else known


CONSTANT_TIME = "CONSTANT_TIME"
LEAKY = "LEAKY"
UNKNOWN = "UNKNOWN"


@dataclass
class Verdict:
    module: str
    observation: str
    secrets: list[str]
    reaching: list[str]
    cone_size: int
    status: str = CONSTANT_TIME
    # Populated only for UNKNOWN: why no verdict could be reached.
    reason: str | None = None

    @property
    def constant_time(self) -> bool:
        """True only for a positively established CONSTANT_TIME verdict.

        UNKNOWN is not constant-time.  Callers that treat a falsy result as "leaky"
        stay safe; callers that treat a truthy result as "safe" stay correct.
        """
        return self.status == CONSTANT_TIME

    def to_dict(self) -> dict:
        d = {
            "module": self.module,
            "observation": self.observation,
            "secrets": self.secrets,
            "reaching_secrets": self.reaching,
            "verdict": self.status,
            "cone_size": self.cone_size,
        }
        if self.reason is not None:
            d["reason"] = self.reason
        return d


def verdict_for(mod: Module, observation: str, secrets: list[str]) -> Verdict:
    """Decide a verdict from an already-built dependency graph.

    Shared by both frontends: the RTL parser and the Yosys netlist reader produce a
    `Module`, and everything after that -- the undriven/unknown-observation refusals,
    the cone walk, the secret intersection -- is identical. Keeping it in one place is
    what makes the differential test between the two frontends meaningful, since any
    divergence has to come from the parsing, not from the analysis.
    """
    # A netlist wire can have several names. Tie the ones the caller used to the graph.
    if observation not in mod.deps and observation in mod.aliases:
        mod.add(observation, set(mod.aliases[observation]))
    for s in secrets:
        for node in mod.aliases.get(s, ()):
            mod.add(node, {s})

    if observation not in mod.deps and observation not in mod.outputs:
        raise UnknownObservation(observation, mod.name, mod.outputs)
    # Declared as an output but never assigned anywhere the parser looked: no driver
    # was read, so the cone is empty and CONSTANT_TIME would assert safety about a
    # signal nothing was checked against.  Note this is *presence* in `deps`, not a
    # non-empty cone: `assign done = 1'b1;` records an assignment with no sources,
    # which is a genuine, fully-analysed constant-time driver.
    if observation not in mod.deps:
        raise UndrivenObservation(observation, mod.name)
    cone = mod.cone([observation])
    reaching = sorted(cone & set(secrets))
    # A leak that was found stands, whatever else could not be resolved. Only a clean
    # answer needs every secret to exist and every path to end at something known.
    if not reaching:
        known = mod.signals.union(mod.inputs, mod.outputs, mod.constants, mod.aliases,
                                  mod.deps, *mod.deps.values())
        missing = sorted(set(secrets) - known)
        if missing or not secrets:
            raise UnknownSecret(missing, mod.name, mod.inputs)
        loose = sorted(cone - mod.deps.keys() - mod.constants - set(mod.inputs))
        if loose:
            raise UndrivenSignal(loose, observation, mod.name)
    return Verdict(
        module=mod.name,
        observation=observation,
        secrets=sorted(secrets),
        reaching=reaching,
        cone_size=len(cone),
        status=LEAKY if reaching else CONSTANT_TIME,
    )


def analyse(src: str, observation: str, secrets: list[str],
            module_name: str | None = None) -> Verdict:
    """Decide constant-timeness of `observation` with respect to `secrets`.

    Raises rather than guessing: `UnsupportedConstruct` if the source is outside the
    readable subset, `UndrivenObservation` if nothing drives the observation.  Use
    `check` for a non-raising call that reports those as UNKNOWN.
    """
    return verdict_for(parse(src, module_name), observation, secrets)


def check(src: str, observation: str, secrets: list[str],
          module_name: str | None = None) -> Verdict:
    """`analyse`, but a refusal becomes an UNKNOWN verdict instead of an exception.

    For callers that must report on every input -- a CLI over many files, CI, an
    agent -- where one unreadable file should not abort the run.  UNKNOWN is never
    silent: it carries the reason, and it is not constant-time.
    """
    return _refusal_to_unknown(
        lambda: analyse(src, observation, secrets, module_name),
        observation, secrets, module_name,
    )


def analyse_netlist(path, observation: str, secrets: list[str],
                    top: str | None = None) -> Verdict:
    """Analyse a Yosys JSON netlist. Raises on refusal, like `analyse`.

    This is the frontend for hierarchical designs: after `flatten`, the constructs
    the RTL parser refuses have been elaborated away, so designs that can only get
    UNKNOWN from the source path get a real verdict here.
    """
    from .netlist import load_netlist

    return verdict_for(load_netlist(path, top), observation, secrets)


def check_netlist(path, observation: str, secrets: list[str],
                  top: str | None = None) -> Verdict:
    """`analyse_netlist`, with refusals reported as UNKNOWN."""
    return _refusal_to_unknown(
        lambda: analyse_netlist(path, observation, secrets, top),
        observation, secrets, top,
    )


def _refusal_to_unknown(fn, observation: str, secrets: list[str],
                        module_name: str | None) -> Verdict:
    """Run `fn`, turning any `AnalysisRefused` into an UNKNOWN verdict."""
    try:
        return fn()
    except AnalysisRefused as e:
        return Verdict(
            module=module_name or "?",
            observation=observation,
            secrets=sorted(secrets),
            reaching=[],
            cone_size=0,
            status=UNKNOWN,
            reason=str(e),
        )
