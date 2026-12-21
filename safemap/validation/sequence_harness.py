"""Differential testing of handle units through call sequences.

Units that take or return library-built structs ("handles", see
`safemap.analysis.handle_types`) cannot be given field-by-field inputs. They
are tested together, one group per library: seeded random sequences of
constructor, observer, borrower, mutator and destructor calls run on the C
oracle (ASan + UBSan) and on the Rust crate, and every call prints its outputs.
When a sequence differs, it is rerun with all calls of one non-producer
function removed, once per such function; a function whose removal alone makes
the rest match is blamed, otherwise every function in the sequence is.
A function is accepted when it was exercised (some printed output depends on
it) in a compared sequence and never blamed. Spec:
docs/superpowers/specs/2026-12-07-api-sequence-validation-design.md
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..analysis.handle_types import pointee_struct
from ..models import FunctionInfo, MigrationPlan
from ..process import run_command
from ..translation.signature_generator import rust_identifier
from . import coverage_guided
from .unit_harness import (
    MIN_DEFINED_FRACTION,
    SCALARS,
    WEAK_COVERAGE,
    UnitBehavior,
    _build_c,
    _build_rust,
    _c_literal,
    _c_print,
    _c_string,
    _jsonable,
    _mined_constants,
    _parse_lines,
    _parse_signature,
    _run_c_oracle,
    _rust_literal,
    _rust_print,
    _rust_string,
    _scalar_value,
    _string_value,
)

MIN_LENGTH, MAX_LENGTH = 2, 8
# Step 3 calls observers on every live handle; libraries such as parson have
# dozens per type. shortcut: at most this many per handle, raise if coverage is low.
FINAL_OBSERVERS = 4
# Nested borrows per step: the Rust rendering repeats the rest of a step in the
# NULL and non-NULL arms of each borrow, so code doubles with every level.
MAX_BORROW_DEPTH = 2
# Mismatching sequences whose blame is computed by removal; the rest are
# explained by a function already blamed, or blame everything they call.
MAX_BLAME_SEQUENCES = 100
MARK = "\x1f"
PRODUCERS = {"constructor", "initializer"}


@dataclass
class _Param:
    c_name: str
    kind: str              # handle | scalar | str | init
    type: str = ""         # handle struct name, or Rust scalar type
    mode: str = ""         # handle: ref | mut | opt | opt_mut | box
    nullable: bool = False


@dataclass
class _Fn:
    name: str
    role: str
    plan: MigrationPlan
    function: FunctionInfo
    params: list[_Param]
    returns: str           # ctor | borrow | init | init_plain | unit | scalar | string | result
    value: str = ""        # Rust scalar printed for scalar/result returns
    ret_type: str = ""     # handle produced (ctor, init, borrow)
    ret_mut: bool = False  # borrow hands out `&mut`
    texts: list[str] = field(default_factory=list)  # string/char literals of the C body

    def handles(self) -> list[_Param]:
        return [p for p in self.params if p.kind == "handle"]


@dataclass
class Group:
    fns: dict[str, _Fn]
    unsupported: dict[str, str]
    types: set[str]
    constants: list[int] = field(default_factory=list)


@dataclass
class Call:
    function: str
    # C parameter name -> value; for a handle parameter the variable id (None = NULL)
    args: dict = field(default_factory=dict)
    target: int | None = None   # variable produced (constructor, initializer, borrower)
    parent: int | None = None   # index of the borrower call whose step this call is in


@dataclass
class Sequence:
    calls: list[Call]
    # variable id -> (handle type, "heap" | "stack" | "borrow" | "borrow_mut")
    vars: dict[int, tuple[str, str]] = field(default_factory=dict)
    sources: dict[int, int] = field(default_factory=dict)  # borrow variable -> variable it borrows from


# ---------------------------------------------------------------- group

def group_functions(plans: list[MigrationPlan], functions: dict[str, FunctionInfo], crate: Path) -> Group:
    """The library's handle functions present in the crate, parsed for sequencing."""
    library = (crate / "src" / "lib.rs").read_text(encoding="utf-8") if (crate / "src" / "lib.rs").exists() else ""
    types = {name for plan in plans for name in plan.handle_types if plan.handle_role}
    fns, unsupported = {}, {}
    for plan in plans:
        if not plan.handle_role or plan.status != "planned":
            continue
        rust = rust_identifier(plan.function).removeprefix("r#")
        if not re.search(rf"\bpub\s+fn\s+(?:r#)?{re.escape(rust)}\s*[(<]", library):
            continue
        parsed, reason = _parse_fn(plan, functions[plan.function], types)
        if parsed is None:
            unsupported[plan.function] = reason
        else:
            fns[plan.function] = parsed
    constants = sorted({c for fn in fns.values() for c in _mined_constants(fn.function.body)})
    return Group(fns, unsupported, types, constants)


def _parse_fn(plan, function, types) -> tuple[_Fn | None, str | None]:
    params, returns = _parse_signature(plan.target_signature)
    if params is None:
        return None, "Target signature could not be parsed"
    rust = dict(params)
    parsed = []
    for parameter in function.parameters:
        name = rust_identifier(parameter.name)
        kind = rust.pop(name, None)
        handle = pointee_struct(parameter.c_type)
        if kind is None:
            if plan.handle_role == "initializer" and handle in types:
                parsed.append(_Param(parameter.name, "init", handle))
                continue
            return None, f"C parameter `{parameter.name}` has no Rust counterpart"
        slot = _param(parameter.name, kind, types)
        if slot is None:
            return None, f"Parameter type `{kind}` is not supported in sequences"
        parsed.append(slot)
    if rust:
        return None, "Rust parameters do not correspond to C parameters"
    fn = _Fn(plan.function, plan.handle_role, plan, function, parsed, "",
             texts=coverage_guided._mined_text(function.body))
    box = re.fullmatch(r"Option<Box<(\w+)>>", returns)
    borrow = re.fullmatch(r"Option<&(mut )?(\w+)>", returns)
    result = re.fullmatch(r"Result<(\w+), i32>", returns)
    if plan.handle_role == "constructor" and box and box.group(1) in types:
        fn.returns, fn.ret_type = "ctor", box.group(1)
    elif plan.handle_role == "borrower" and borrow and borrow.group(2) in types:
        fn.returns, fn.ret_type, fn.ret_mut = "borrow", borrow.group(2), bool(borrow.group(1))
    elif plan.handle_role == "initializer":
        target = next((p.type for p in parsed if p.kind == "init"), None)
        if result and result.group(1) == target:
            fn.returns, fn.ret_type = "init", target
        elif returns == target:
            fn.returns, fn.ret_type = "init_plain", target
        else:
            return None, f"Initializer return `{returns}` is not supported"
    elif returns == "()":
        fn.returns = "unit"
    elif returns in SCALARS:
        fn.returns, fn.value = "scalar", returns
    elif returns == "Option<String>":
        fn.returns = "string"
    elif result and result.group(1) in SCALARS:
        fn.returns, fn.value = "result", result.group(1)
    else:
        return None, f"Return type `{returns}` is not supported in sequences"
    return fn, None


def _param(c_name: str, kind: str, types: set[str]) -> _Param | None:
    for pattern, mode in (
        (r"Box<(\w+)>", "box"), (r"&mut (\w+)", "mut"), (r"&(\w+)", "ref"),
        (r"Option<&mut (\w+)>", "opt_mut"), (r"Option<&(\w+)>", "opt"),
    ):
        match = re.fullmatch(pattern, kind)
        if match and match.group(1) in types:
            return _Param(c_name, "handle", match.group(1), mode)
    if kind in SCALARS:
        return _Param(c_name, "scalar", kind)
    if kind in {"&str", "Option<&str>"}:
        return _Param(c_name, "str", "str", nullable=kind != "&str")
    # shortcut: slices, mutable strings and scalar out-references are not
    # generated in sequences yet; such units stay not_harnessable.
    return None


# ---------------------------------------------------------------- generation

def generate_sequences(group: Group, rng: random.Random, count: int) -> list[Sequence]:
    return [_Generator(group, rng).sequence() for _ in range(count)]


class _Generator:
    def __init__(self, group: Group, rng: random.Random):
        self.group, self.rng = group, rng
        self.seq = Sequence([])
        self.owned: list[int] = []

    def fns(self, role: str) -> list[_Fn]:
        return [fn for fn in self.group.fns.values() if fn.role == role]

    def sequence(self) -> Sequence:
        rng = self.rng
        length = rng.randint(MIN_LENGTH, MAX_LENGTH)
        for _ in range(rng.choice([1, 1, 2])):
            self.produce()
        guard = 0
        while len(self.seq.calls) < length and guard < 4 * MAX_LENGTH:
            guard += 1
            live = list(self.owned)
            if not live or rng.random() < 0.1:
                self.produce()
                continue
            var = rng.choice(live)
            role = rng.choice(["observer", "mutator", "borrower"])
            if role == "observer":
                self.observe(var)
            elif role == "mutator":
                self.mutate(var)
            else:
                self.borrow(var)
        for var in list(self.owned):
            type_ = self.seq.vars[var][0]
            observers = [fn for fn in self.fns("observer") if self._fits(fn, type_)]
            for fn in rng.sample(observers, min(FINAL_OBSERVERS, len(observers))):
                self.call(fn, var)
            if self.seq.vars[var][1] == "heap":
                destructors = [fn for fn in self.fns("destructor") if self._fits(fn, type_, box=True)]
                if destructors:
                    self.call(rng.choice(destructors), var)
        return self.seq

    # -- helpers

    def new_var(self, type_: str, kind: str) -> int:
        var = len(self.seq.vars)
        self.seq.vars[var] = (type_, kind)
        return var

    def values(self, fn: _Fn, handles: dict) -> dict:
        args = {}
        for param in fn.params:
            if param.kind == "handle":
                args[param.c_name] = handles.get(param.c_name)
            elif param.kind == "scalar":
                args[param.c_name] = _scalar_value(param.type, self.rng, self.group.constants)
            elif param.kind == "str":
                if param.nullable and self.rng.random() < 0.2:
                    args[param.c_name] = None
                elif fn.texts and self.rng.random() < 0.3:
                    # Literals of the C body ('0', "true", ...): random text rarely parses.
                    args[param.c_name] = self.rng.choice(fn.texts) + (
                        _string_value(self.rng) if self.rng.random() < 0.5 else "")
                else:
                    args[param.c_name] = _string_value(self.rng)
        return args

    def _fits(self, fn: _Fn, type_: str, box: bool = False, mutable: bool | None = None) -> bool:
        """`fn` takes exactly one handle, of `type_` (as a Box when `box`)."""
        handles = fn.handles()
        if len(handles) != 1 or handles[0].type != type_:
            return False
        if box != (handles[0].mode == "box"):
            return False
        return mutable is None or mutable or handles[0].mode not in {"mut", "opt_mut"}

    def produce(self, type_: str | None = None, heap: bool = False) -> int | None:
        producers = [
            fn for fn in self.group.fns.values()
            if fn.role in PRODUCERS and not fn.handles()
            and (type_ is None or fn.ret_type == type_) and (not heap or fn.role == "constructor")
        ]
        if not producers:
            return None
        fn = self.rng.choice(producers)
        var = self.new_var(fn.ret_type, "heap" if fn.role == "constructor" else "stack")
        self.seq.calls.append(Call(fn.name, self.values(fn, {}), target=var))
        self.owned.append(var)
        if not heap:
            self.observe(var)
        return var

    def call(self, fn: _Fn, var: int, parent: int | None = None) -> Call:
        param = fn.handles()[0]
        call = Call(fn.name, self.values(fn, {param.c_name: var}), parent=parent)
        if param.mode in {"opt", "opt_mut"} and self.rng.random() < 0.15:
            call.args[param.c_name] = None
        self.seq.calls.append(call)
        if param.mode == "box" and var in self.owned:
            self.owned.remove(var)
        return call

    def observe(self, var: int, parent: int | None = None) -> None:
        observers = [fn for fn in self.fns("observer") if self._fits(fn, self.seq.vars[var][0])]
        if observers:
            self.call(self.rng.choice(observers), var, parent)

    def mutate(self, var: int, depth: int = 0, again: _Fn | None = None) -> None:
        type_ = self.seq.vars[var][0]
        options = []
        for fn in self.fns("mutator"):
            handles = fn.handles()
            writes = [p for p in handles if p.type == type_ and p.mode in {"mut", "opt_mut"}]
            others = [p for p in handles if p not in writes[:1]]
            if writes and all(p.mode == "box" for p in others):
                options.append((fn, writes[0], others))
        if again is not None:
            options = [option for option in options if option[0] is again]
        if not options:
            return
        fn, write, consumed = self.rng.choice(options)
        handles = {write.c_name: var}
        for param in consumed:
            fresh = self.produce(param.type, heap=True)
            if fresh is None:
                return
            handles[param.c_name] = fresh
        self.seq.calls.append(Call(fn.name, self.values(fn, handles)))
        for param in consumed:
            self.owned.remove(handles[param.c_name])
        self.observe(var)
        # Repeating a mutation reaches capacity, duplicate and "already set" paths.
        if self.rng.random() < 0.5 and depth < 2:
            self.mutate(var, depth + 1, fn)

    def borrow(self, var: int, parent: int | None = None, depth: int = 1) -> None:
        type_ = self.seq.vars[var][0]
        mutable = parent is None or self.seq.vars[var][1] != "borrow"
        borrowers = [fn for fn in self.fns("borrower") if self._fits(fn, type_, mutable=mutable)]
        if not borrowers:
            return
        fn = self.rng.choice(borrowers)
        call = self.call(fn, var, parent)
        index = len(self.seq.calls) - 1
        target = self.new_var(fn.ret_type, "borrow_mut" if fn.ret_mut else "borrow")
        call.target = target
        self.seq.sources[target] = var
        current = target
        for _ in range(self.rng.randint(1, 3)):
            kind = self.seq.vars[current][1]
            choice = self.rng.choice(["observer", "mutator", "borrower"])
            if choice == "mutator" and kind == "borrow_mut":
                mutators = [fn for fn in self.fns("mutator") if self._fits(fn, self.seq.vars[current][0], mutable=True)
                            and fn.handles()[0].mode in {"mut", "opt_mut"}]
                if mutators:
                    self.call(self.rng.choice(mutators), current, index)
                    self.observe(current, index)
            elif choice == "borrower" and depth < MAX_BORROW_DEPTH:
                before = len(self.seq.calls)
                self.borrow(current, index, depth + 1)
                if len(self.seq.calls) > before:
                    return  # the nested step ends this one: its borrow is the newest
            else:
                self.observe(current, index)


def remove_function(sequence: Sequence, name: str) -> Sequence:
    """The sequence without any call of `name`, nor the steps of its borrows."""
    dropped: set[int] = set()
    calls = []
    for index, call in enumerate(sequence.calls):
        if call.function == name or (call.parent is not None and call.parent in dropped):
            dropped.add(index)
            continue
        calls.append(call)
    # Re-point parents at the new indices.
    remap, kept = {}, 0
    for index in range(len(sequence.calls)):
        if index not in dropped:
            remap[index] = kept
            kept += 1
    renumbered = [Call(c.function, dict(c.args), c.target, remap.get(c.parent) if c.parent is not None else None)
                  for c in calls]
    return Sequence(renumbered, dict(sequence.vars), dict(sequence.sources))


# ---------------------------------------------------------------- rendering

class _SequenceSpec:
    """Duck-typed for unit_harness._build_c/_build_rust: one unit, one case per sequence."""

    def __init__(self, group: Group, sequences: list[Sequence], unit_id: str):
        self.group, self.values = group, sequences
        self.plan = MigrationPlan(unit_id=unit_id, target_signature="", patterns=[], constraints=[],
                                  validation_requirements=[], function=unit_id)
        self.function = FunctionInfo(unit_id, "void", [], "", "", 0, 0)

    def render_c(self, index: int) -> str:
        lines = [f"static void sm_unit_{index}(int k) {{", "    switch (k) {"]
        for k, sequence in enumerate(self.values):
            lines.append(f"    case {k}: {{ " + _c_sequence(self.group, sequence) + f" sm_end({k}); break; }}")
        lines += ["    }", "}"]
        return "\n".join(lines)

    def render_rust(self, index: int, crate: str) -> str:
        # One function per sequence: rustc's memory grows with function size.
        lines = [
            f"fn sm_s{k}() -> String {{ let mut o = String::new(); "
            + _rust_sequence(self.group, sequence, crate) + " o }"
            for k, sequence in enumerate(self.values)
        ]
        lines += [f"pub fn sm_unit_{index}(k: usize) -> String {{", "    match k {"]
        lines += [f"        {k} => sm_s{k}()," for k in range(len(self.values))]
        lines += ["        _ => String::new(),", "    }", "}"]
        return "\n".join(lines)


def _c_sequence(group: Group, sequence: Sequence) -> str:
    out = []
    for var, (type_, kind) in sequence.vars.items():
        if kind == "stack":
            out.append(f"struct {type_} sm_hs{var}; memset(&sm_hs{var}, 0, sizeof sm_hs{var});")
        out.append(f"struct {type_} *sm_h{var} = NULL;")
    for i, call in enumerate(sequence.calls):
        fn = group.fns[call.function]
        for param in fn.params:
            value = call.args.get(param.c_name)
            if param.kind == "str" and value is not None:
                out.append(f"char sm_s{i}_{param.c_name}[] = {_c_string(value)};")
    for i, call in enumerate(sequence.calls):
        fn = group.fns[call.function]
        args, needs = [], []
        for param in fn.params:
            value = call.args.get(param.c_name)
            if param.kind == "handle":
                if value is None:
                    args.append("NULL")
                else:
                    args.append(f"sm_h{value}")
                    if param.mode in {"ref", "mut", "box"}:
                        needs.append(f"sm_h{value}")
            elif param.kind == "init":
                args.append(f"&sm_hs{call.target}")
            elif param.kind == "scalar":
                args.append(_c_literal(value, param.type))
            else:
                args.append("NULL" if value is None else f"sm_s{i}_{param.c_name}")
        expr = f"{fn.function.name}({', '.join(args)})"
        t = call.target
        if fn.returns in {"ctor", "borrow"}:
            body = f'sm_h{t} = {expr}; printf(sm_h{t} ? " +" : " NULL");'
        elif fn.returns == "init":
            body = (f'{{ long long sm_r = (long long){expr}; if (sm_r == 0) {{ sm_h{t} = &sm_hs{t}; printf(" +"); }} '
                    f'else {{ printf(" err"); sm_i(sm_r); }} }}')
        elif fn.returns == "init_plain":
            body = f'{expr}; sm_h{t} = &sm_hs{t}; printf(" +");'
        elif fn.returns == "unit":
            body = f"{expr};"
        elif fn.returns == "scalar":
            body = f"{{ {fn.function.return_type} sm_r = {expr}; {_c_print('sm_r', fn.value)} }}"
        elif fn.returns == "string":
            body = f"sm_s((const char *){expr});"
        else:  # result: the raw C status / value, as the per-function harness prints it
            body = f"{{ long long sm_r = (long long){expr}; sm_i(sm_r); }}"
        # A freed or moved handle is never used again (C keeps a rejected one: leak, leaks are off).
        body += "".join(f" sm_h{call.args[p.c_name]} = NULL;" for p in fn.params
                        if p.kind == "handle" and p.mode == "box" and call.args.get(p.c_name) is not None)
        out.append(f'printf(" \\037{fn.name}");')
        out.append(f'if ({" && ".join(needs)}) {{ {body} }} else {{ printf(" SKIP"); }}' if needs else body)
    return " ".join(out)


def _rust_sequence(group: Group, sequence: Sequence, crate: str) -> str:
    out = []
    for var, (type_, kind) in sequence.vars.items():
        if kind in {"heap", "stack"}:
            out.append(f"let mut sm_h{var}: Option<Box<{crate}::{type_}>> = None;")
    for i, call in enumerate(sequence.calls):
        for param in group.fns[call.function].params:
            value = call.args.get(param.c_name)
            if param.kind == "str" and value is not None:
                out.append(f"let sm_s{i}_{param.c_name}: String = String::from({_rust_string(value)});")
    out.append(_rust_calls(group, sequence, crate, list(range(len(sequence.calls))), frozenset()))
    return " ".join(out)


def _rust_calls(group, sequence, crate, indices: list[int], absent: frozenset) -> str:
    """`absent`: borrow variables that are NULL on the C side here (their
    borrower returned NULL or was skipped): optional parameters get `None`,
    required ones make the call print SKIP, exactly as in C."""
    out, position = [], 0
    while position < len(indices):
        i = indices[position]
        position += 1
        call = sequence.calls[i]
        fn = group.fns[call.function]
        if fn.returns == "borrow":
            step = []
            while position < len(indices) and _within(sequence, indices[position], i):
                step.append(indices[position])
                position += 1
            out.append(_rust_borrow(group, sequence, crate, i, step, absent))
        else:
            out.append(_rust_call(group, sequence, crate, i, absent))
    return " ".join(out)


def _within(sequence: Sequence, index: int, borrower: int) -> bool:
    parent = sequence.calls[index].parent
    while parent is not None:
        if parent == borrower:
            return True
        parent = sequence.calls[parent].parent
    return False


def _rust_args(fn: _Fn, call: Call, index: int, sequence: Sequence, absent: frozenset):
    """Argument expressions, the owned handles that must be present, and
    whether a required handle is absent (the call prints SKIP)."""
    args, needs, takes = [], [], []
    for param in fn.params:
        value = call.args.get(param.c_name)
        if param.kind == "handle":
            if value is None or value in absent:
                if not param.mode.startswith("opt"):
                    return args, needs, takes, True
                args.append("None")
                continue
            if sequence.vars[value][1].startswith("borrow"):
                ref = {"ref": "&*", "opt": "&*", "mut": "&mut *", "opt_mut": "&mut *"}[param.mode]
                expr = f"{ref}sm_b{value}"
                args.append(f"Some({expr})" if param.mode.startswith("opt") else expr)
                continue
            if param.mode == "box":
                needs.append(f"sm_h{value}.is_some()")
                takes.append(f"let sm_a{value} = sm_h{value}.take().unwrap();")
                args.append(f"sm_a{value}")
            elif param.mode in {"ref", "mut"}:
                deref = "as_deref_mut" if param.mode == "mut" else "as_deref"
                needs.append(f"sm_h{value}.is_some()")
                takes.append(f"let sm_a{value} = sm_h{value}.{deref}().unwrap();")
                args.append(f"sm_a{value}")
            else:
                args.append(f"sm_h{value}.{'as_deref_mut' if param.mode == 'opt_mut' else 'as_deref'}()")
        elif param.kind == "scalar":
            args.append(_rust_literal(value, param.type))
        elif param.kind == "str":
            if value is None:
                args.append("None")
            else:
                args.append(f"Some(sm_s{index}_{param.c_name}.as_str())" if param.nullable
                            else f"sm_s{index}_{param.c_name}.as_str()")
    return args, needs, takes, False


def _guarded(fn: _Fn, needs, takes, body: str, skip: str) -> str:
    head = f'o.push_str(" \\u{{1f}}{fn.name}");'
    if not needs:
        return f"{head} {{ {' '.join(takes)} {body} }}"
    return f"{head} if {' && '.join(needs)} {{ {' '.join(takes)} {body} }} else {{ o.push_str(\" SKIP\"); {skip} }}"


def _rust_call(group, sequence, crate, index: int, absent: frozenset) -> str:
    call = sequence.calls[index]
    fn = group.fns[call.function]
    args, needs, takes, skipped = _rust_args(fn, call, index, sequence, absent)
    if skipped:
        return f'o.push_str(" \\u{{1f}}{fn.name} SKIP");'
    expr = f"{crate}::{rust_identifier(fn.name)}({', '.join(args)})"
    t = call.target
    if fn.returns == "ctor":
        body = f'sm_h{t} = {expr}; o.push_str(if sm_h{t}.is_some() {{ " +" }} else {{ " NULL" }});'
    elif fn.returns == "init":
        body = (f'match {expr} {{ Ok(sm_v) => {{ sm_h{t} = Some(Box::new(sm_v)); o.push_str(" +"); }} '
                'Err(sm_e) => { o.push_str(" err"); sm_i(&mut o, sm_e as i128); } }')
    elif fn.returns == "init_plain":
        body = f'sm_h{t} = Some(Box::new({expr})); o.push_str(" +");'
    elif fn.returns == "unit":
        body = f"{expr};"
    elif fn.returns == "scalar":
        body = f"let sm_r = {expr}; {_rust_print('sm_r', fn.value)}"
    elif fn.returns == "string":
        body = f"let sm_r = {expr}; sm_s(&mut o, sm_r.as_deref());"
    else:
        body = (f"match {expr} {{ Ok(sm_v) => {{ {_rust_print('sm_v', fn.value)} }} "
                "Err(sm_e) => { sm_i(&mut o, sm_e as i128); } }")
    return _guarded(fn, needs, takes, body, "")


def _rust_borrow(group, sequence, crate, index: int, step: list[int], absent: frozenset) -> str:
    call = sequence.calls[index]
    fn = group.fns[call.function]
    args, needs, takes, skipped = _rust_args(fn, call, index, sequence, absent)
    without = _rust_calls(group, sequence, crate, step, absent | {call.target})
    if skipped:
        return f'o.push_str(" \\u{{1f}}{fn.name} SKIP"); {without}'
    expr = f"{crate}::{rust_identifier(fn.name)}({', '.join(args)})"
    inner = _rust_calls(group, sequence, crate, step, absent)
    body = (f'match {expr} {{ None => {{ o.push_str(" NULL"); {without} }} '
            f'Some(sm_b{call.target}) => {{ o.push_str(" +"); {inner} }} }}')
    return _guarded(fn, needs, takes, body, without)


def describe(group: Group, sequence: Sequence) -> list[str]:
    """Readable calls, for feedback and the transcript."""
    lines = []
    for call in sequence.calls:
        handles = {p.c_name for p in group.fns[call.function].handles()}
        args = ", ".join(
            f"{name}={'NULL' if value is None else f'h{value}'}" if name in handles
            else f"{name}={_jsonable(value)!r}"
            for name, value in call.args.items()
        )
        target = f"h{call.target} = " if call.target is not None else ""
        lines.append(f"{target}{call.function}({args})")
    return lines


# ---------------------------------------------------------------- running

def validate_sequences(
    c_source: Path,
    rust_root: Path,
    work: Path,
    functions: list[FunctionInfo],
    plans: list[MigrationPlan],
    structs,
    unit_ids: list[str],
    *,
    cases: int,
    seed: int,
    include_dirs: list[str] | None = None,
    guided: bool = True,
) -> dict[str, UnitBehavior]:
    by_name = {item.name: item for item in functions}
    wanted = {plan.unit_id: plan for plan in plans if plan.unit_id in unit_ids and plan.handle_role}
    results: dict[str, UnitBehavior] = {}
    group = group_functions(plans, by_name, rust_root)

    def verdict(plan, status, reason) -> UnitBehavior:
        return UnitBehavior(plan.unit_id, plan.function, status, reason, seed=seed, harness="sequence")

    for unit_id, plan in wanted.items():
        if plan.function in group.unsupported:
            results[unit_id] = verdict(plan, "not_harnessable", group.unsupported[plan.function])
        elif plan.function not in group.fns:
            results[unit_id] = verdict(plan, "not_harnessable", "Function is not in the crate")
    testable = {u: p for u, p in wanted.items() if u not in results}
    if not testable:
        return results
    reachable = _reachable_types(group)
    observed = {p.type for fn in group.fns.values() if fn.role == "observer" for p in fn.handles()}
    for unit_id, plan in list(testable.items()):
        fn = group.fns[plan.function]
        used = {p.type for p in fn.handles()} | ({fn.ret_type} if fn.ret_type else set())
        if used - reachable:
            results[unit_id] = verdict(plan, "untestable_no_constructor",
                                       "No accepted constructor builds " + ", ".join(sorted(used - reachable)))
        elif fn.role != "destructor" and (_touched(fn) - observed):
            results[unit_id] = verdict(plan, "untestable_no_observer",
                                       "No accepted observer reads " + ", ".join(sorted(_touched(fn) - observed)))
        if unit_id in results:
            del testable[unit_id]
    if not testable:
        return results

    seq_work = work / "sequences"
    seq_work.mkdir(parents=True, exist_ok=True)
    key = ",".join(sorted(group.types))
    sequences = generate_sequences(group, random.Random(f"{seed}:seq:{key}"), cases)
    c_lines, undefined, rust_lines, failure = _run_batch(c_source, rust_root, seq_work / "main", group,
                                                         sequences, include_dirs, seed)
    if failure:
        for unit_id, plan in testable.items():
            results[unit_id] = verdict(plan, "harness_build_failed", failure)
        return results
    mismatched = [k for k in range(len(sequences)) if k in c_lines and rust_lines.get(k) != c_lines[k]]
    blamed = _blame_all(c_source, rust_root, seq_work / "blame", group, sequences, mismatched, include_dirs, seed,
                        c_lines, rust_lines)
    coverage = _coverage(c_source, seq_work / "coverage", group, sequences, c_lines, include_dirs, seed) if guided else {}
    _write_transcript(seq_work, group, sequences, c_lines, rust_lines)

    for unit_id, plan in testable.items():
        results[unit_id] = _function_verdict(
            plan, group, group.fns[plan.function], sequences, c_lines, rust_lines, undefined, blamed, coverage, seed,
        )
    return results


def _touched(fn: _Fn) -> set[str]:
    """Handle types whose state this function produces or changes (needs an observer)."""
    types = {fn.ret_type} if fn.ret_type else set()
    return types | {p.type for p in fn.handles() if p.mode in {"mut", "opt_mut"}}


def _reachable_types(group: Group) -> set[str]:
    """Types an available producer builds, or that a borrower reaches from one.
    A type that some function consumes (`Box<T>` stored into a parent) is only
    reachable through a borrower if it also has a producer: what the borrower
    hands out was put there from outside."""
    consumed = {p.type for fn in group.fns.values() if fn.role == "mutator" for p in fn.handles() if p.mode == "box"}
    reachable = {fn.ret_type for fn in group.fns.values() if fn.role in PRODUCERS}
    while True:
        added = {
            fn.ret_type for fn in group.fns.values()
            if fn.role == "borrower" and fn.handles()[0].type in reachable
            and fn.ret_type not in reachable and fn.ret_type not in consumed
        }
        if not added:
            return reachable
        reachable |= added


def _run_batch(c_source, rust_root, work, group, sequences, include_dirs, seed):
    """C lines, undefined case indices, Rust lines, or a build failure reason."""
    work.mkdir(parents=True, exist_ok=True)
    spec = _SequenceSpec(group, sequences, "sequences")
    scratch: dict = {}
    c_binary, kept = _build_c(c_source, work, [spec], scratch, include_dirs or [], seed)
    if not kept:
        return {}, [], {}, (next(iter(scratch.values())).reason if scratch else "C sequence harness failed to build")
    rust_binary, kept = _build_rust(rust_root, work, [spec], scratch, seed)
    if not kept:
        return {}, [], {}, (next(iter(scratch.values())).reason if scratch else "Rust sequence harness failed to build")
    c_lines, undefined, _ = _run_c_oracle(c_binary, 0, len(sequences), work, stop_early=False)
    rust = run_command([str(rust_binary), "0"], work, timeout=600)
    rust_lines = {key: value.strip() for key, value in _parse_lines(rust.stdout).items()}
    return c_lines, undefined, rust_lines, None


def blame(sequence: Sequence, matched_without: dict[str, bool]) -> set[str]:
    """b2: the functions whose removal alone makes the sequence match are the
    suspects (the others' outputs matched); if no removal does, every
    function in the sequence is. With several suspects the caller looks for
    one already blamed unambiguously elsewhere (see _blame_all)."""
    fixes = {name for name, matched in matched_without.items() if matched}
    return fixes or {call.function for call in sequence.calls}


def _first_producer_diff(group: Group, sequence: Sequence, c_line: str, rust_line: str) -> str | None:
    """The producer whose own printed result is the first output that differs
    (e.g. a value built where C returned NULL), if that is where they part."""
    c_parts, rust_parts = _segments(c_line), _segments(rust_line or "")
    for index, call in enumerate(sequence.calls):
        if index >= len(c_parts) or index >= len(rust_parts) or c_parts[index] != rust_parts[index]:
            if index < len(c_parts) and index < len(rust_parts) and group.fns[call.function].role in PRODUCERS:
                return call.function
            return None
    return None


def _blame_all(c_source, rust_root, work, group, sequences, mismatched, include_dirs, seed,
               c_lines=None, rust_lines=None) -> dict[str, int]:
    """Function -> index of a sequence that blames it."""
    original_c, original_rust = c_lines or {}, rust_lines or {}

    def unexplained(k) -> set[str]:
        # Producers cannot be removed; one whose own result differs first is the culprit.
        culprit = _first_producer_diff(group, sequences[k], original_c.get(k, ""), original_rust.get(k, ""))
        return {culprit} if culprit else {c.function for c in sequences[k].calls}
    blamed: dict[str, int] = {}
    analysed = mismatched[:MAX_BLAME_SEQUENCES]
    variants, owners = [], []
    for k in analysed:
        names = sorted({c.function for c in sequences[k].calls if group.fns[c.function].role not in PRODUCERS})
        for name in names:
            variants.append(remove_function(sequences[k], name))
            owners.append((k, name))
    outcome: dict[int, dict[str, bool]] = {k: {} for k in analysed}
    if variants:
        c_lines, _, rust_lines, failure = _run_batch(c_source, rust_root, work, group, variants, include_dirs, seed)
        for index, (k, name) in enumerate(owners):
            outcome[k][name] = not failure and index in c_lines and rust_lines.get(index) == c_lines[index]
    log = []
    suspects = {k: blame(sequences[k], outcome[k]) if any(outcome[k].values()) else unexplained(k)
                for k in analysed}
    # Unambiguous first: one suspect, or nothing explains it (all blamed).
    for k in analysed:
        if len(suspects[k]) == 1 or not any(outcome[k].values()):
            for name in suspects[k]:
                blamed.setdefault(name, k)
    # Several suspects: explained by one already blamed, else all of them.
    for k in analysed:
        if len(suspects[k]) > 1 and any(outcome[k].values()) and not suspects[k] & set(blamed):
            for name in suspects[k]:
                blamed.setdefault(name, k)
    for k in analysed:
        log.append(f"{k}\tsuspects: {sorted(suspects[k])}\tblamed: {sorted(suspects[k] & set(blamed))}")
    work.mkdir(parents=True, exist_ok=True)
    (work / "blame.txt").write_text("\n".join(log) + "\n", encoding="utf-8")
    for k in mismatched[MAX_BLAME_SEQUENCES:]:
        names = unexplained(k)
        if not {c.function for c in sequences[k].calls} & set(blamed):
            for name in names:
                blamed.setdefault(name, k)
    return blamed


def _segments(line: str) -> list[tuple[str, str]]:
    # `\x1f` counts as whitespace for str.strip(): the line may have lost its first marker.
    parts = [part.strip() for part in line.split(MARK)]
    if parts and not parts[0]:
        parts = parts[1:]
    return [(part.split(" ", 1)[0], part.split(" ", 1)[1] if " " in part else "") for part in parts]


def _exercised(group: Group, sequence: Sequence, line: str) -> dict[str, bool]:
    """Per function in the sequence: some printed output depends on one of its calls."""
    segments = _segments(line)
    result = {call.function: False for call in sequence.calls}
    if len(segments) != len(sequence.calls):
        return result  # aborted (PANIC) or truncated: nothing counts

    def root(var):
        while var in sequence.sources:
            var = sequence.sources[var]
        return var

    touched = []
    for call in sequence.calls:
        fn = group.fns[call.function]
        vars_ = {call.args[p.c_name] for p in fn.handles() if call.args.get(p.c_name) is not None}
        if call.target is not None:
            vars_.add(call.target)
        touched.append(vars_)

    def linked(i, j) -> bool:
        """Call j reads what call i built or changed: the same handle, or a
        borrow of the same type from the same owner (an observer of the
        parent itself does not see a child's state)."""
        for a in touched[i]:
            for b in touched[j]:
                if a == b:
                    return True
                kinds = (sequence.vars[a][1], sequence.vars[b][1])
                if (root(a) == root(b) and sequence.vars[a][0] == sequence.vars[b][0]
                        and any(kind.startswith("borrow") for kind in kinds)):
                    return True
        return False

    values = []
    for (name, rest) in segments:
        values.append(rest not in {"", "+", "NULL", "SKIP"})
    for i, call in enumerate(sequence.calls):
        if segments[i][1] == "SKIP":
            continue
        fn = group.fns[call.function]
        if fn.role == "destructor":
            result[call.function] = True
            continue
        if fn.returns in {"ctor", "borrow", "init", "init_plain"} and segments[i][1] != "+":
            # NULL / err: nothing was built, later output on that handle is about NULL.
            result[call.function] |= values[i]
            continue
        if values[i] or any(values[j] and linked(i, j) for j in range(i + 1, len(sequence.calls))):
            result[call.function] = True
    return result


def _function_verdict(plan, group, fn, sequences, c_lines, rust_lines, undefined, blamed, coverage, seed) -> UnitBehavior:
    containing = [k for k, s in enumerate(sequences) if any(c.function == fn.name for c in s.calls)]
    result = UnitBehavior(plan.unit_id, plan.function, "failed", seed=seed, harness="sequence",
                          cases=len(containing))
    defined = [k for k in containing if k in c_lines]
    result.defined_cases = len(defined)
    result.undefined_cases = len(containing) - len(defined)
    result.sequences = len(defined)
    for k in defined:
        if rust_lines.get(k) == c_lines[k]:
            result.matched += 1
        else:
            result.mismatched += 1
    if fn.name in coverage:
        result.edges, result.edges_covered = coverage[fn.name]
        result.random_edges_covered = result.edges_covered
    if not containing:
        result.status, result.reason = "not_exercised", "Never called in a generated sequence"
        return result
    if len(defined) < MIN_DEFINED_FRACTION * len(containing):
        result.status = "insufficient_defined_inputs"
        result.reason = f"C oracle had undefined behavior on {result.undefined_cases}/{len(containing)} sequences"
        return result
    if fn.name in blamed:
        k = blamed[fn.name]
        result.reason = f"Blamed for a differing sequence ({result.mismatched}/{len(defined)} sequences differed)"
        result.first_mismatch = {
            "case": k,
            "inputs": {"sequence": describe(group, sequences[k])},
            "c": c_lines.get(k, "").replace(MARK, "@"),
            "rust": rust_lines.get(k, "<no output>").replace(MARK, "@"),
        }
        return result
    exercised = any(
        _exercised(group, sequences[k], c_lines[k]).get(fn.name) for k in defined
    )
    if not exercised:
        result.status = "not_exercised"
        result.reason = "No compared sequence printed an output that depends on this function"
        return result
    result.status = "passed"
    result.no_observable_output = fn.role == "destructor"
    result.reason = (
        f"{len(defined)} defined sequences compared; {result.undefined_cases} undefined-behavior sequences excluded"
        + ("; accepted, no observable output" if result.no_observable_output else "")
    )
    if result.edges:
        result.weakly_validated = result.edges_covered < WEAK_COVERAGE * result.edges
        result.reason += f"; edge coverage {result.edges_covered}/{result.edges}"
    return result


def _write_transcript(work: Path, group, sequences, c_lines, rust_lines) -> None:
    rows = []
    for k, sequence in enumerate(sequences):
        c = c_lines.get(k, "<undefined>")
        rust = rust_lines.get(k, "<no output>")
        rows.append(f"{k}\t{'same' if c == rust else 'DIFF'}\t{c}")
        if c != rust:
            rows.append(f"{k}\trust\t{rust}")
        rows.append(f"{k}\tcalls\t" + "; ".join(describe(group, sequence)))
    (work / "transcript.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- coverage

def _coverage(c_source, work, group, sequences, c_lines, include_dirs, seed) -> dict[str, tuple[int, int]]:
    """Function -> (edges, edges covered by defined sequences), from one
    SanitizerCoverage build of every group function; each function's guard
    range starts at its entry guard, named through the symbol table."""
    work.mkdir(parents=True, exist_ok=True)
    runtime = work / "sm_cov_runtime.c"
    runtime.write_text(coverage_guided.RUNTIME, encoding="utf-8")
    allow = work / "allowlist.txt"
    allow.write_text("src:*\n" + "".join(f"fun:{fn.function.name}\n" for fn in group.fns.values()), encoding="utf-8")
    flags = ["-fno-sanitize=undefined", "-fsanitize-coverage=trace-pc-guard,pc-table",
             f"-fsanitize-coverage-allowlist={allow}", "-no-pie"]
    spec = _SequenceSpec(group, sequences, "coverage")
    binary, kept = _build_c(c_source, work, [spec], {}, include_dirs or [], seed,
                            extra_flags=flags, extra_sources=[runtime])
    if not kept:
        return {}
    pcs: dict[int, int] = {}
    hits = coverage_guided._run(binary, 0, len(sequences), work, pcs=pcs)
    if hits is None or not pcs:
        return {}
    entries, total, per_case = hits
    symbols = _symbols(binary)
    names = {}
    for guard, pc in pcs.items():
        name = _symbol_at(symbols, pc)
        if name in group.fns:
            names[guard] = name
    ordered = sorted(entries)
    coverage = {}
    for position, entry in enumerate(ordered):
        if entry not in names:
            continue
        high = ordered[position + 1] if position + 1 < len(ordered) else total + 1
        covered = set()
        for k, edges in per_case.items():
            if k in c_lines:
                covered |= {e for e in edges if entry <= e < high}
        coverage[names[entry]] = (high - entry, len(covered))
    return coverage


def _symbols(binary: Path) -> list[tuple[int, str]]:
    listed = run_command(["nm", "--defined-only", str(binary)], binary.parent, timeout=60)
    found = []
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in {"t", "T"}:
            found.append((int(parts[0], 16), parts[2]))
    return sorted(found)


def _symbol_at(symbols, pc: int) -> str | None:
    best = None
    for address, name in symbols:
        if address > pc:
            break
        best = name
    return best
