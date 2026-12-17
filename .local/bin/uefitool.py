#!/usr/bin/env python3
"""Decode current Linux UEFI settings (/sys/firmware/efi/efivars) using a firmware ROM binary.

Outputs either a JSON array or a human-readable nested menu tree.

Requires:
  - uefiextract: sudo apt install uefitool-cli
  - ifrextractor (IFRExtractor-RS) in PATH, ~/.local/bin, or ~/.cargo/bin
"""

from __future__ import annotations

import argparse
import json
import operator
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

EFIVARS_DIR = Path("/sys/firmware/efi/efivars")
ATTRIBUTE_HEADER_SIZE = 4  # each efivars file starts with a 4-byte attribute field
GUID_GROUPS = 5  # Hyphen-separated groups after the variable name.
BINARY_ARITY = 2
CONDITIONAL_ARITY = 3
ORPHAN_TAB = "(not linked from menu)"

_QUOTED = r'"((?:[^"\\]|\\.)*)"'
_HEX = r"0x([0-9A-Fa-f]+)"
_INT = r"(0x[0-9A-Fa-f]+|\d+)"

VARSTORE_RE = re.compile(
    rf"VarStore(?:Efi)? Guid: ([0-9A-Fa-f-]+), VarStoreId: {_HEX}, "
    rf'(?:Attributes: 0x[0-9A-Fa-f]+, )?Size: {_HEX}, Name: "([^"]+)"'
)
GET_RE = re.compile(rf"Get VarStoreId: {_HEX}, VarStoreInfo: {_HEX}, VarStoreType: {_HEX}")
# EFI_IFR_TYPE_NUM_SIZE_8 through _64, followed by EFI_IFR_TYPE_BOOLEAN.
GET_WIDTHS = {0: 1, 1: 2, 2: 4, 3: 8, 4: 1}
IFR_NO_DATA = 2  # IFRExtractor-RS also returns nonzero for modules without forms.
PROMPT_RE = re.compile(rf"(OneOf|CheckBox|Numeric) Prompt: {_QUOTED}")
VARREF_RE = re.compile(rf"VarStoreId: {_HEX}, VarOffset: {_HEX}, Flags: [^,\s]+(?:, Size: (\d+))?")
QUESTION_ID_RE = re.compile(rf"QuestionId: {_HEX}")
OPTION_RE = re.compile(rf"OneOfOption Option: {_QUOTED} Value: {_INT}")
FORM_RE = re.compile(rf"Form FormId: {_HEX}, Title: {_QUOTED}")
REF_FORM_RE = re.compile(rf"Ref Prompt: {_QUOTED}.*?FormId: {_HEX}")
EQ_ID_VAL_RE = re.compile(rf"EqIdVal QuestionId: {_HEX}, Value: {_INT}")
EQ_ID_VAL_LIST_RE = re.compile(rf"EqIdValList QuestionId: {_HEX}, Values: \[([^\]]*)\]")
QUESTION_REF1_RE = re.compile(rf"QuestionRef1 QuestionId: {_HEX}")
UINT_VAL_RE = re.compile(rf"Uint(?:8|16|32|64) Value: {_INT}")

CONDITION_OPS = frozenset({"SuppressIf", "GrayOutIf", "DisableIf"})
QUESTION_OPS = frozenset({"OneOf", "CheckBox", "Numeric", "String", "Password", "OrderedList"})
UINT_OPS = frozenset({"Uint8", "Uint16", "Uint32", "Uint64"})
REFERENCE_OPS = frozenset({"Get", "QuestionRef1", "EqIdVal", "EqIdValList"})
UNARY_OPS = frozenset({"Not", "BitwiseNot"})
LOGICAL_OPS = frozenset({"And", "Or"})
BINARY_VALUE_OPS: dict[str, Callable[[int, int], int]] = {
    "Equal": lambda a, b: int(a == b),
    "NotEqual": lambda a, b: int(a != b),
    "LessThan": lambda a, b: int(a < b),
    "LessEqual": lambda a, b: int(a <= b),
    "GreaterThan": lambda a, b: int(a > b),
    "GreaterEqual": lambda a, b: int(a >= b),
    "BitwiseAnd": operator.and_,
    "BitwiseOr": operator.or_,
}
EXPRESSION_OPS = (
    frozenset(BINARY_VALUE_OPS) | LOGICAL_OPS | UNARY_OPS | UINT_OPS | REFERENCE_OPS | {"True", "False", "Conditional"}
)

INSTALL_HINTS = {
    "ifrextractor": (
        "\nGet a prebuilt binary from https://github.com/LongSoft/IFRExtractor-RS/releases\n"
        "  gh release download -R LongSoft/IFRExtractor-RS -p '*_linux.zip' -D /tmp\n"
        "  unzip -o /tmp/ifrextractor_*_linux.zip -d ~/.local/bin && chmod +x ~/.local/bin/ifrextractor\n"
        "Or build with Cargo:\n"
        "  cargo install --git https://github.com/LongSoft/IFRExtractor-RS"
    ),
    "uefiextract": "\nInstall with: sudo apt install uefitool-cli",
}


class Tag(StrEnum):
    """Name a filterable property of a menu path."""

    HIDDEN = "hidden"
    HIDDEN_UNKNOWN = "hidden-unknown"
    GRAYED = "grayed"
    GRAYED_UNKNOWN = "grayed-unknown"
    MISSING = "missing"


TAG_LABELS = {
    Tag.HIDDEN: ("[H]", "hidden/unreachable in IFR"),
    Tag.HIDDEN_UNKNOWN: ("[H?]", "visibility unknown"),
    Tag.GRAYED: ("[G]", "grayed out"),
    Tag.GRAYED_UNKNOWN: ("[G?]", "grayout unknown"),
    Tag.MISSING: ("[M]", "value unavailable"),
}
TREE_LEGEND = "# Tags: " + ", ".join(f"{symbol} {label}" for symbol, label in TAG_LABELS.values())
DEFAULT_EXCLUDED = frozenset({Tag.HIDDEN, Tag.MISSING})

Visibility = Literal["visible", "unknown", "hidden"]
GrayOutState = Literal["no", "yes", "unknown"]
VIS_RANK: dict[Visibility, int] = {"hidden": 0, "unknown": 1, "visible": 2}
GRAYOUT_RANK: dict[GrayOutState, int] = {"yes": 0, "unknown": 1, "no": 2}


class UefiToolError(RuntimeError):
    """User-facing error reported cleanly by main()."""


class VarId(NamedTuple):
    """Identify a UEFI variable by name and lowercase vendor GUID."""

    name: str
    guid: str


EfiVars = dict[VarId, bytes]

# The MSI IFR suppresses the User label at 0 and the Administrator label at 1.
SYSTEM_ACCESS_VAR = VarId("SystemAccess", "e770bb69-bcb4-4d04-9e97-23ff9456feac")
ACCESS_LEVEL_VALUES = {"admin": 0, "user": 1}
DEFAULT_ACCESS = "admin"
DEFAULT_TAB = "Settings"


class QuestionRef(NamedTuple):
    """Locate a question's stored value by variable, byte offset and byte count."""

    var: VarId
    offset: int
    nbytes: int


class Option(NamedTuple):
    """Pair a menu label with its stored integer value."""

    label: str
    value: int


class SettingKey(NamedTuple):
    """Identify duplicate settings, optionally distinguishing menu paths."""

    variable: VarId
    offset: int
    prompt: str
    path: tuple[str, ...]


@dataclass(frozen=True)
class MenuState:
    """Visibility and grayout restrictions inherited along one menu path."""

    visibility: Visibility = "visible"
    grayout: GrayOutState = "no"

    @property
    def rank(self) -> tuple[int, int]:
        """Prefer visible paths first, then paths without grayout restrictions."""
        return VIS_RANK[self.visibility], GRAYOUT_RANK[self.grayout]

    def merge(self, other: MenuState) -> MenuState:
        """Keep the stricter of the two states for each restriction."""
        return MenuState(
            min(self.visibility, other.visibility, key=VIS_RANK.__getitem__),
            min(self.grayout, other.grayout, key=GRAYOUT_RANK.__getitem__),
        )

    def apply(self, op: str, condition: bool | None) -> MenuState:
        """Apply an IFR condition, treating None as an unknown result."""
        if condition is False:
            return self
        if op == "GrayOutIf":
            return self.merge(MenuState(grayout="yes" if condition else "unknown"))
        return self.merge(MenuState(visibility="hidden" if condition else "unknown"))


@dataclass(frozen=True)
class Setting:
    """A decoded question and its state along one menu path."""

    variable: VarId
    offset: int
    bits: int
    type: str
    prompt: str
    value: int | None
    value_text: str
    options: list[Option]
    form_path: tuple[str, ...]
    state: MenuState

    @property
    def top_tab(self) -> str | None:
        """Return the first menu below the root, if present."""
        return self.form_path[1] if len(self.form_path) > 1 else None

    @property
    def tags(self) -> tuple[Tag, ...]:
        """Return independent visibility, grayout and value tags in display order."""
        tags = []
        if self.state.visibility == "hidden":
            tags.append(Tag.HIDDEN)
        elif self.state.visibility == "unknown":
            tags.append(Tag.HIDDEN_UNKNOWN)
        if self.state.grayout == "yes":
            tags.append(Tag.GRAYED)
        elif self.state.grayout == "unknown":
            tags.append(Tag.GRAYED_UNKNOWN)
        if self.value is None:
            tags.append(Tag.MISSING)
        return tuple(tags)

    def to_dict(self, access: str) -> dict[str, Any]:
        """Prepare a JSON record with a hexadecimal byte offset."""
        return {
            "variable": self.variable.name,
            "guid": self.variable.guid,
            "offset": f"0x{self.offset:04x}",
            "bits": self.bits,
            "type": self.type,
            "prompt": self.prompt,
            "value": self.value,
            "value_text": self.value_text,
            "options": self.options,
            "form_path": self.form_path,
            "visibility": self.state.visibility,
            "grayout": self.state.grayout,
            "assumed_access": None if access == "auto" else access,
        }


@dataclass
class IfrNode:
    """One IFR opcode with its original text and nested instructions."""

    op: str
    text: str
    children: list[IfrNode] = field(default_factory=list)


@dataclass(frozen=True)
class IfrContext:
    """FormSet-local identifiers and the current UEFI variable snapshot."""

    varstores: dict[int, VarId]
    qmap: dict[int, QuestionRef]
    efivars: EfiVars
    condition_vars: EfiVars


@dataclass
class TreeNode:
    """A display menu grouping settings and submenus by title."""

    children: dict[str, TreeNode] = field(default_factory=dict)
    settings: list[Setting] = field(default_factory=list)


@dataclass(frozen=True)
class Form:
    """An indexed form with the restrictions surrounding its definition."""

    title: str
    node: IfrNode
    state: MenuState


@dataclass(frozen=True)
class MenuPath:
    """A route to a form, including ancestor IDs for cycle detection."""

    form_id: int
    titles: tuple[str, ...]
    state: MenuState
    ancestors: frozenset[int] = frozenset()


def find_tool(name: str) -> str:
    """Locate an executable in PATH, ~/.local/bin, ~/.cargo/bin, or alongside this script."""
    found = shutil.which(name)
    if found:
        return found

    for base in (Path.home() / ".local" / "bin", Path.home() / ".cargo" / "bin", Path(__file__).resolve().parent):
        candidate = base / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    msg = f"required tool '{name}' not found{INSTALL_HINTS.get(name, '')}"
    raise UefiToolError(msg)


def extract_ifr_texts(fw_path: Path, uefiextract: str, ifrextractor: str) -> list[str]:
    """Extract en-US IFR text for every Setup form package in the firmware image."""
    with tempfile.TemporaryDirectory(prefix="uefi_dump_") as tmpdir:
        tmp = Path(tmpdir)
        fw_copy = tmp / fw_path.name
        shutil.copy2(fw_path, fw_copy)

        proc = subprocess.run(  # noqa: S603
            [uefiextract, str(fw_copy), "all"],
            check=False,
            cwd=tmp,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        dump_dir = tmp / f"{fw_path.name}.dump"
        if proc.returncode != 0 or not dump_dir.is_dir():
            msg = f"uefiextract failed:\n{proc.stderr}"
            raise UefiToolError(msg)

        candidates = sorted(dump_dir.glob("**/*Setup/1 PE32 image section/body.bin"))
        if not candidates:
            candidates = sorted(dump_dir.glob("**/*PE32 image section/body.bin"))

        return extract_packages(candidates, ifrextractor)


def extract_packages(candidates: list[Path], ifrextractor: str) -> list[str]:
    """Collect usable packages and report failed modules without flooding stderr."""
    packages: list[str] = []
    failures: list[str] = []
    for body in candidates:
        proc = subprocess.run(  # noqa: S603
            [ifrextractor, str(body), "lang", "en-US"],
            check=False,
            cwd=body.parent,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if proc.returncode:
            detail = proc.stderr.strip() or proc.stdout.strip() or "no diagnostic output"
            if proc.returncode == IFR_NO_DATA and detail == "No IFR data found":
                continue
            failures.append(f"{body.parent.parent.name} (exit {proc.returncode}): {detail}")
            continue
        for txt_file in sorted(body.parent.glob(f"{body.name}.*.uefi.ifr.txt")):
            content = txt_file.read_text(encoding="utf-8", errors="replace")
            if VARSTORE_RE.search(content):
                packages.append(content)

    if failures:
        msg = f"ifrextractor failed for {len(failures)}/{len(candidates)} modules. First failure: {failures[0]}"
        if not packages:
            raise UefiToolError(msg)
        print(f"Warning: results may be incomplete. {msg}", file=sys.stderr)
    if not packages:
        msg = "No supported IFR form packages found in firmware image."
        raise UefiToolError(msg)
    return packages


def load_efivars(efivars_dir: Path, *, allow_missing: bool = False) -> EfiVars:
    """Load accessible UEFI variables and strip their attribute headers."""
    if not efivars_dir.is_dir():
        msg = f"efivars directory not found: {efivars_dir}"
        raise UefiToolError(msg)

    by_id: EfiVars = {}
    failures = 0
    reason = "no variable files found"
    for entry in efivars_dir.iterdir():
        parts = entry.name.rsplit("-", GUID_GROUPS)
        if len(parts) != GUID_GROUPS + 1:
            continue
        var = VarId(parts[0], "-".join(parts[1:]).lower())
        try:
            raw = entry.read_bytes()
        except OSError as exc:
            failures += 1
            reason = str(exc)
            continue
        if len(raw) < ATTRIBUTE_HEADER_SIZE:
            failures += 1
            reason = f"truncated attribute header: {entry.name}"
            continue
        by_id[var] = raw[ATTRIBUTE_HEADER_SIZE:]
    if not by_id:
        msg = f"No readable EFI variables in {efivars_dir} ({failures} failed): {reason}"
        if not allow_missing:
            raise UefiToolError(msg)
        print(f"Warning: {msg}. Showing settings without current values.", file=sys.stderr)
    return by_id


def collect_varstores(formset: IfrNode) -> dict[int, VarId]:
    """Map local VarStore IDs to UEFI variable identities."""
    varstores: dict[int, VarId] = {}
    for node in formset.children:
        if m := VARSTORE_RE.match(node.text):
            varstores[int(m[2], 16)] = VarId(m[4], m[1].lower())
    return varstores


def parse_varref(text: str, varstores: dict[int, VarId]) -> tuple[VarId, int, int] | None:
    """Resolve a question's variable, byte offset and width in bits."""
    vm = VARREF_RE.search(text)
    if not vm:
        return None
    vsid = int(vm.group(1), 16)
    var = varstores.get(vsid)
    if var is None:
        return None
    bits = int(vm.group(3)) if vm.group(3) else 8
    return var, int(vm.group(2), 16), bits


def read_value(payload: bytes | None, offset: int, nbytes: int) -> int | None:
    """Read an unsigned little-endian value or return None for missing or truncated data."""
    if payload is None or offset + nbytes > len(payload):
        return None
    return int.from_bytes(payload[offset : offset + nbytes], "little")


def describe_value(kind: str, raw_val: int | None, opts: list[Option]) -> str:
    """Return the checkbox or option label, or an empty string if unavailable."""
    if raw_val is None:
        return ""
    if kind == "CheckBox" and not opts:
        return "Enabled" if raw_val else "Disabled"
    return next((opt.label for opt in opts if opt.value == raw_val), "")


def parse_ifr_tree(txt: str) -> list[IfrNode]:
    """Parse tab-indented IFRExtractor-RS output into a forest of IfrNodes."""
    joined: list[tuple[int, str]] = []
    for raw_line in txt.splitlines():
        if raw_line.startswith(("\t", "FormSet ", "End")):
            depth = len(raw_line) - len(raw_line.lstrip("\t"))
            text = raw_line[depth:].strip()
            if text:
                joined.append((depth, text))
        elif joined:
            prev_depth, prev_text = joined[-1]
            joined[-1] = (prev_depth, f"{prev_text} {raw_line.strip()}")

    roots: list[IfrNode] = []
    stack: list[tuple[int, IfrNode]] = []
    for depth, text in joined:
        op = text.split(maxsplit=1)[0]
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if op == "End":
            continue
        node = IfrNode(op=op, text=text)
        (stack[-1][1].children if stack else roots).append(node)
        stack.append((depth, node))
    return roots


def index_questions(nodes: list[IfrNode], varstores: dict[int, VarId]) -> dict[int, QuestionRef]:
    """Index stored questions by ID for condition evaluation within one FormSet."""
    qmap: dict[int, QuestionRef] = {}
    stack = list(nodes)
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.op not in QUESTION_OPS:
            continue
        qm = QUESTION_ID_RE.search(node.text)
        varref = parse_varref(node.text, varstores)
        if not qm or varref is None:
            continue
        var, voff, bits = varref
        qmap.setdefault(int(qm.group(1), 16), QuestionRef(var, voff, max(1, bits // 8)))
    return qmap


def flatten_expr(node: IfrNode) -> list[IfrNode]:
    """Flatten nested expression opcodes into stack evaluation order."""
    out = [node]
    for child in node.children:
        out.extend(flatten_expr(child))
    return out


def eval_binary_op(op: str, a: int | None, b: int | None) -> int | None:
    """Evaluate a binary operation, allowing And and Or to resolve some unknown inputs."""
    if op == "And":
        if a == 0 or b == 0:
            return 0
        return None if (a is None or b is None) else 1
    if op == "Or":
        if a or b:
            return 1
        return None if (a is None or b is None) else 0
    if a is None or b is None:
        return None
    fn = BINARY_VALUE_OPS.get(op)
    return fn(a, b) if fn else None


def read_store_value(text: str, ctx: IfrContext) -> int | None:
    """Read an IFR Get operand from a buffer store, leaving unsupported types unknown."""
    match = GET_RE.match(text)
    if not match:
        return None
    var = ctx.varstores.get(int(match[1], 16))
    width = GET_WIDTHS.get(int(match[3], 16))
    if var is None or width is None:
        return None
    return read_value(ctx.condition_vars.get(var), int(match[2], 16), width)


def eval_question_expr(node: IfrNode, ctx: IfrContext) -> int | None:
    """Read or compare a referenced question, returning None if its value is unavailable."""

    def qval(qid: int) -> int | None:
        qref = ctx.qmap.get(qid)
        return None if qref is None else read_value(ctx.condition_vars.get(qref.var), qref.offset, qref.nbytes)

    if node.op == "QuestionRef1":
        qm = QUESTION_REF1_RE.match(node.text)
        return qval(int(qm.group(1), 16)) if qm else None
    if node.op == "EqIdVal":
        em = EQ_ID_VAL_RE.match(node.text)
        if not em:
            return None
        v = qval(int(em.group(1), 16))
        return None if v is None else int(v == int(em.group(2), 0))
    lm = EQ_ID_VAL_LIST_RE.match(node.text)
    if not lm:
        return None
    v = qval(int(lm.group(1), 16))
    vals = {int(x.strip(), 0) for x in lm.group(2).split(",") if x.strip()}
    return None if v is None else int(v in vals)


def eval_expr_step(node: IfrNode, stack: list[int | None], ctx: IfrContext) -> bool:
    """Apply one RPN opcode to stack. Returns False if the opcode is unsupported or stack underflows."""
    op = node.op
    if op in {"True", "False"}:
        stack.append(int(op == "True"))
    elif op in UINT_OPS:
        um = UINT_VAL_RE.match(node.text)
        stack.append(int(um.group(1), 0) if um else None)
    elif op in REFERENCE_OPS:
        stack.append(read_store_value(node.text, ctx) if op == "Get" else eval_question_expr(node, ctx))
    elif op in UNARY_OPS:
        if not stack:
            return False
        a = stack.pop()
        stack.append(None if a is None else (int(not a) if op == "Not" else ~a))
    elif op == "Conditional":
        if len(stack) < CONDITIONAL_ARITY:
            return False
        c, b, a = stack.pop(), stack.pop(), stack.pop()
        stack.append(None if a is None else (b if a else c))
    elif op in BINARY_VALUE_OPS or op in LOGICAL_OPS:
        if len(stack) < BINARY_ARITY:
            return False
        b, a = stack.pop(), stack.pop()
        stack.append(eval_binary_op(op, a, b))
    else:
        return False
    return True


def eval_expr_node(expr_root: IfrNode, ctx: IfrContext) -> bool | None:
    """Evaluate an IFR condition or return None for an indeterminate or malformed expression."""
    stack: list[int | None] = []
    for node in flatten_expr(expr_root):
        if not eval_expr_step(node, stack, ctx):
            return None
    return bool(stack[0]) if (len(stack) == 1 and stack[0] is not None) else None


def walk_scope(
    nodes: list[IfrNode], ctx: IfrContext, state: MenuState = MenuState()
) -> Iterator[tuple[IfrNode, MenuState]]:
    """Unwrap conditions at one IFR level, preserving the state of each child."""
    for node in nodes:
        if node.op not in CONDITION_OPS:
            yield node, state
            continue
        body = node.children
        condition = None
        if body and body[0].op in EXPRESSION_OPS:
            condition = eval_expr_node(body[0], ctx)
            body = body[1:]
        yield from walk_scope(body, ctx, state.apply(node.op, condition))


def decode_question_node(
    node: IfrNode,
    ctx: IfrContext,
    path: tuple[str, ...],
    state: MenuState,
) -> Setting | None:
    """Decode a supported question with its current value and unsuppressed options."""
    varref = parse_varref(node.text, ctx.varstores)
    pm = PROMPT_RE.match(node.text)
    if varref is None or not pm:
        return None
    var, voff, bits = varref
    kind = pm.group(1)

    opts = [
        Option(mo.group(1), int(mo.group(2), 0))
        for child, option_state in walk_scope(node.children, ctx)
        if option_state.visibility != "hidden"
        if (mo := OPTION_RE.match(child.text))
    ]
    raw_val = read_value(ctx.efivars.get(var), voff, max(1, bits // 8))
    return Setting(
        variable=var,
        offset=voff,
        bits=bits,
        type=kind,
        prompt=pm.group(2),
        value=raw_val,
        value_text=describe_value(kind, raw_val, opts),
        options=opts,
        form_path=path,
        state=state,
    )


def child_paths(path: MenuPath, forms: dict[int, Form], ctx: IfrContext) -> Iterator[MenuPath]:
    """Follow local form references without revisiting an ancestor."""
    ancestors = path.ancestors | {path.form_id}
    for item, state in walk_scope(forms[path.form_id].node.children, ctx, path.state):
        if not (ref := REF_FORM_RE.match(item.text)):
            continue
        target = int(ref[2], 16)
        if target in forms and target not in ancestors:
            form = forms[target]
            titles = (*path.titles, form.title or ref[1])
            yield MenuPath(target, titles, state.merge(form.state), ancestors)


def walk_paths(forms: dict[int, Form], ctx: IfrContext) -> Iterator[MenuPath]:
    """Expand each distinct path once, preserving alternate routes and condition states."""
    if not forms:
        return
    root_id = next(iter(forms))
    root = forms[root_id]
    queue = deque([MenuPath(root_id, (root.title,), root.state)])
    seen = set(queue)
    reached: set[int] = set()
    while queue:
        path = queue.popleft()
        reached.add(path.form_id)
        yield path
        for child in child_paths(path, forms, ctx):
            if child not in seen:
                seen.add(child)
                queue.append(child)

    for fid, form in forms.items():
        if fid not in reached:
            titles = (root.title, ORPHAN_TAB, form.title)
            yield MenuPath(fid, titles, MenuState("hidden", form.state.grayout))


def collect_formset(formset: IfrNode, ctx: IfrContext) -> Iterator[Setting]:
    """Yield settings for each menu path, including unlinked forms."""
    forms = {
        int(match[1], 16): Form(match[2], node, state)
        for node, state in walk_scope(formset.children, ctx)
        if (match := FORM_RE.match(node.text))
    }
    for path in walk_paths(forms, ctx):
        for item, state in walk_scope(forms[path.form_id].node.children, ctx, path.state):
            if setting := decode_question_node(item, ctx, path.titles, state):
                yield setting


def decode_all_settings(ifr_texts: list[str], efivars: EfiVars, access: str) -> Iterator[Setting]:
    """Decode each FormSet independently so local identifiers cannot collide."""
    condition_vars = efivars
    if access != "auto":
        condition_vars = efivars | {SYSTEM_ACCESS_VAR: bytes([ACCESS_LEVEL_VALUES[access]])}
    for txt in ifr_texts:
        for formset in parse_ifr_tree(txt):
            if formset.op != "FormSet":
                continue
            varstores = collect_varstores(formset)
            ctx = IfrContext(varstores, index_questions(formset.children, varstores), efivars, condition_vars)
            yield from collect_formset(formset, ctx)


def parse_csv_items(values: list[str], allowed: frozenset[str] | None, flag: str) -> set[str]:
    """Normalize repeated comma-separated arguments and reject unsupported choices."""
    items = {part.strip().casefold() for v in values for part in v.split(",")}
    if "" in items:
        msg = f"{flag} requires non-empty items"
        raise UefiToolError(msg)
    if allowed is not None:
        invalid = sorted(items - allowed)
        if invalid:
            msg = f"invalid value(s) for {flag}: {', '.join(invalid)} (choose from {', '.join(sorted(allowed))})"
            raise UefiToolError(msg)
    return items


@dataclass(frozen=True)
class Filters:
    """Normalized CLI selection, with shortcuts expanded and exclusions applied last."""

    tabs: frozenset[str]
    excluded: frozenset[Tag]
    search: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Filters:
        """Validate independent tab and tag selections before extracting the ROM."""
        if args.show_all and (args.include or args.tabs):
            msg = "--all cannot be combined with --include or --tabs"
            raise UefiToolError(msg)
        tabs = parse_csv_items(args.tabs or [DEFAULT_TAB], None, "--tabs")
        include = parse_csv_items(args.include, frozenset({"hidden", "missing", "all"}), "--include")
        exclude = parse_csv_items(args.exclude, frozenset(tag.value for tag in Tag), "--exclude")
        included = DEFAULT_EXCLUDED if args.show_all or "all" in include else frozenset(map(Tag, include))
        return cls(
            tabs=frozenset() if args.show_all or "all" in tabs else frozenset(tabs),
            excluded=(DEFAULT_EXCLUDED - included) | frozenset(map(Tag, exclude)),
            search=(args.search or "").casefold(),
        )

    def matching_paths(self, rows: Iterable[Setting]) -> Iterator[Setting]:
        """Restrict candidate paths and report unknown tabs even when the search misses."""
        available: set[str] = set()
        for row in rows:
            if row.top_tab:
                available.add(row.top_tab)
            if self.tabs and (row.top_tab or "").casefold() not in self.tabs:
                continue
            if (
                self.search
                and self.search not in row.prompt.casefold()
                and self.search not in "/".join(row.form_path).casefold()
            ):
                continue
            yield row
        unknown = self.tabs - {name.casefold() for name in available}
        if unknown and available:
            msg = f"unknown tab(s): {', '.join(sorted(unknown))}. Available: {', '.join(sorted(available))}; use --tabs all"
            raise UefiToolError(msg)

    def select(self, rows: Iterable[Setting], *, per_path: bool) -> list[Setting]:
        """Filter tree paths individually, but judge JSON settings by their best matching path."""
        paths = self.matching_paths(rows)
        if per_path:
            matches = (row for row in paths if row.prompt.strip() and self.excluded.isdisjoint(row.tags))
            return deduplicate(matches, per_path=True)
        return [row for row in deduplicate(paths, per_path=False) if self.excluded.isdisjoint(row.tags)]


def deduplicate(rows: Iterable[Setting], *, per_path: bool) -> list[Setting]:
    """Keep the highest-ranked match per path for tree output or per setting for JSON."""
    best: dict[SettingKey, Setting] = {}
    for row in rows:
        path = row.form_path if per_path else ()
        key = SettingKey(row.variable, row.offset, row.prompt, path)
        if key not in best or row.state.rank > best[key].state.rank:
            best[key] = row
    return list(best.values())


def format_setting_line(row: Setting) -> str:
    """Format a setting with its label or raw value and applicable state tags."""
    val = row.value_text or (str(row.value) if row.value is not None else "(missing)")
    tags = "".join(TAG_LABELS[tag][0] for tag in row.tags)
    suffix = f" {tags}" if tags else ""
    return f"{row.prompt} = {val}{suffix}"


def format_tree(rows: list[Setting], access: str) -> str:
    """Render the tag legend followed by nested menus or an empty-result message."""
    note = "auto (no assumption)" if access == "auto" else f"{access} (assumed)"
    lines = [TREE_LEGEND, f"# Access: {note}"]
    if not rows:
        return "\n".join([*lines, "No matching settings.", ""])

    root = TreeNode()
    for row in rows:
        cur = root
        for segment in row.form_path:
            cur = cur.children.setdefault(segment or "(unnamed)", TreeNode())
        cur.settings.append(row)

    def render(node: TreeNode, depth: int) -> None:
        indent = "  " * depth
        lines.extend(f"{indent}{format_setting_line(s)}" for s in node.settings)
        for name, child in node.children.items():
            lines.append(f"{indent}{name}")
            render(child, depth + 1)

    render(root, 0)
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    """Define the CLI options, defaults and usage examples."""
    parser = argparse.ArgumentParser(
        description=(
            "Decode current Linux UEFI settings. By default, show the Settings tab assuming admin access, "
            "omit hidden and missing settings, but keep unknown and grayed-out ones. "
            "Visibility is estimated from local IFR references starting at each FormSet's first form, "
            "not the vendor GUI. For firmware without a Settings tab, use --tabs all."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s E7E03IMS.1I0 --search wake\n"
            "  %(prog)s E7E03IMS.1I0 -a -f json -o settings.json\n"
            "  %(prog)s E7E03IMS.1I0 --include hidden --exclude grayed,grayed-unknown\n"
            "  %(prog)s E7E03IMS.1I0 --access auto --search memory"
        ),
    )
    parser.add_argument("firmware", type=Path, help="Path to BIOS/UEFI firmware binary (e.g. E7E03IMS.1I0)")
    parser.add_argument(
        "-f",
        "--format",
        choices=("tree", "json"),
        default="tree",
        help="Tree filters named paths individually (default); JSON includes unnamed questions and applies "
        "tag filters to the best path per setting within the selected tabs and search results.",
    )
    parser.add_argument("-o", "--output", type=Path, help="Write output to file (default: stdout)")
    parser.add_argument(
        "--tabs",
        action="append",
        default=None,
        metavar="NAMES",
        help=(
            "Filter by top-level BIOS tab(s), comma-separated or repeatable (e.g. Settings,Overclocking), "
            "or 'all' for every tab (default: Settings)"
        ),
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="ITEMS",
        help=(
            "Include extra categories: hidden, missing, all (comma-separated or repeatable). "
            "all means hidden and missing; it does not change tabs"
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="ITEMS",
        help="Exclude tags (comma-separated or repeatable; overrides --include): "
        + ", ".join(f"{tag} {symbol}" for tag, (symbol, _) in TAG_LABELS.items()),
    )
    parser.add_argument(
        "-a",
        "--all",
        dest="show_all",
        action="store_true",
        help="Shortcut for --include all --tabs all; cannot be combined with --include or --tabs",
    )
    parser.add_argument(
        "--search", metavar="TEXT", help="Case-insensitive substring of a prompt or menu path (e.g. Settings/Advanced)"
    )
    parser.add_argument(
        "--access",
        choices=(*ACCESS_LEVEL_VALUES, "auto"),
        default=DEFAULT_ACCESS,
        help=(
            "Assume SystemAccess for IFR conditions only (default: %(default)s). "
            "auto uses the measured value or leaves it unknown."
        ),
    )
    parser.add_argument(
        "--efivars",
        type=Path,
        default=EFIVARS_DIR,
        metavar="DIR",
        help="Existing efivars directory (default: %(default)s). For offline decoding, use -a with an empty directory.",
    )
    return parser


def run(args: argparse.Namespace) -> None:
    """Decode and filter firmware settings, then write the requested output format."""
    if not args.firmware.is_file():
        msg = f"firmware file not found: {args.firmware}"
        raise UefiToolError(msg)
    if args.output and args.output.exists() and args.output.samefile(args.firmware):
        msg = "Output must not overwrite the input firmware. Choose a different -o path."
        raise UefiToolError(msg)

    filters = Filters.from_args(args)
    uefiextract = find_tool("uefiextract")
    ifrextractor = find_tool("ifrextractor")
    efivars = load_efivars(args.efivars, allow_missing=Tag.MISSING not in filters.excluded)
    ifr_texts = extract_ifr_texts(args.firmware, uefiextract, ifrextractor)

    settings = decode_all_settings(ifr_texts, efivars, args.access)
    rows = filters.select(settings, per_path=args.format == "tree")
    if args.format == "tree":
        out_text = format_tree(rows, args.access)
    else:
        ordered = sorted(rows, key=lambda s: (s.variable, s.offset))
        out_text = json.dumps([r.to_dict(args.access) for r in ordered], ensure_ascii=False, indent=2) + "\n"

    if args.output:
        args.output.write_text(out_text, encoding="utf-8")
        print(f"Wrote {len(rows)} settings to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(out_text)


def main() -> None:
    """Run the CLI and report expected failures without a traceback."""
    try:
        run(build_parser().parse_args())
    except (UefiToolError, OSError) as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
