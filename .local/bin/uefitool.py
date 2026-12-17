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
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable

EFIVARS_DIR = Path("/sys/firmware/efi/efivars")
ATTRIBUTE_HEADER_SIZE = 4  # each efivars file starts with a 4-byte attribute field
ORPHAN_TAB = "(not linked from menu)"

_QUOTED = r'"((?:[^"\\]|\\.)*)"'
_HEX = r"0x([0-9A-Fa-f]+)"
_INT = r"(0x[0-9A-Fa-f]+|\d+)"

VARSTORE_RE = re.compile(rf'VarStore Guid: ([0-9A-Fa-f-]+), VarStoreId: {_HEX}, Size: {_HEX}, Name: "([^"]+)"')
PROMPT_RE = re.compile(rf"(OneOf|CheckBox|Numeric) Prompt: {_QUOTED}")
VARREF_RE = re.compile(rf"VarStoreId: {_HEX}, VarOffset: {_HEX}, Flags: \S+(?:, Size: (\d+))?")
QUESTION_ID_RE = re.compile(rf"QuestionId: {_HEX}")
OPTION_RE = re.compile(rf"OneOfOption Option: {_QUOTED} Value: {_INT}")
FORM_RE = re.compile(rf"Form FormId: {_HEX}, Title: {_QUOTED}")
REF_FORM_RE = re.compile(rf"Ref Prompt: {_QUOTED}.*?FormId: {_HEX}")
EQ_ID_VAL_RE = re.compile(rf"EqIdVal QuestionId: {_HEX}, Value: {_INT}")
EQ_ID_VAL_LIST_RE = re.compile(rf"EqIdValList QuestionId: {_HEX}, Values: \[([^\]]*)\]")
QUESTION_REF1_RE = re.compile(rf"QuestionRef1 QuestionId: {_HEX}")
UINT_VAL_RE = re.compile(rf"Uint(?:8|16|32|64) Value: {_INT}")

CONDITION_OPS = frozenset({"SuppressIf", "GrayOutIf", "DisableIf"})
ITEM_OPS = frozenset({"Ref", "OneOf", "CheckBox", "Numeric"})
QUESTION_OPS = frozenset({"OneOf", "CheckBox", "Numeric", "String", "Password", "OrderedList"})
UINT_OPS = frozenset({"Uint8", "Uint16", "Uint32", "Uint64"})
QUESTION_EXPR_OPS = frozenset({"QuestionRef1", "EqIdVal", "EqIdValList"})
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
    frozenset(BINARY_VALUE_OPS)
    | LOGICAL_OPS
    | UNARY_OPS
    | UINT_OPS
    | QUESTION_EXPR_OPS
    | {"True", "False", "Conditional"}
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

TREE_LEGEND = (
    "# Tags: [H] hidden from BIOS menu, [U] visibility unknown (volatile/unreadable condition), "
    "[G] grayed out, [M] efivar missing/unreadable"
)

INCLUDE_CHOICES = frozenset({"hidden", "missing", "all"})
EXCLUDE_CHOICES = frozenset({"unknown", "grayout"})

Visibility = Literal["visible", "unknown", "hidden"]
GrayOutState = Literal["no", "yes", "unknown"]
VIS_RANK: dict[Visibility, int] = {"hidden": 0, "unknown": 1, "visible": 2}
GRAYOUT_RANK: dict[GrayOutState, int] = {"yes": 0, "unknown": 1, "no": 2}


class UefiToolError(RuntimeError):
    """User-facing error reported cleanly by main()."""


class VarId(NamedTuple):
    name: str
    guid: str


class QuestionRef(NamedTuple):
    var: VarId
    offset: int
    nbytes: int


class Option(NamedTuple):
    label: str
    value: int


class SettingKey(NamedTuple):
    variable: str
    offset: int
    prompt: str


@dataclass(frozen=True)
class Setting:
    variable: str
    offset: int
    bits: int
    type: str
    prompt: str
    value: int | None
    value_text: str
    options: list[Option]
    form_path: list[str]
    visibility: Visibility
    grayout: GrayOutState

    @property
    def top_tab(self) -> str | None:
        return self.form_path[1] if len(self.form_path) > 1 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "variable": self.variable,
            "offset": f"0x{self.offset:04x}",
            "bits": self.bits,
            "type": self.type,
            "prompt": self.prompt,
            "value": self.value,
            "value_text": self.value_text,
            "options": self.options,
            "form_path": self.form_path,
            "visibility": self.visibility,
            "grayout": self.grayout,
        }


@dataclass(frozen=True)
class EfiVars:
    by_id: dict[VarId, bytes]
    by_name: dict[str, bytes]

    def payload(self, var: VarId) -> bytes | None:
        payload = self.by_id.get(var)
        return payload if payload is not None else self.by_name.get(var.name)


@dataclass
class IfrNode:
    op: str
    text: str
    children: list[IfrNode] = field(default_factory=list)


@dataclass(frozen=True)
class IfrContext:
    varstores: dict[int, VarId]
    qmap: dict[int, QuestionRef]
    efivars: EfiVars


@dataclass
class TreeNode:
    children: dict[str, TreeNode] = field(default_factory=dict)
    settings: list[Setting] = field(default_factory=list)


def state_rank(vis: Visibility, gray: GrayOutState) -> tuple[int, int]:
    return (VIS_RANK[vis], GRAYOUT_RANK[gray])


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

        ifr_texts: list[str] = []
        for body in candidates:
            subprocess.run(  # noqa: S603
                [ifrextractor, str(body), "lang", "en-US"],
                check=False,
                cwd=body.parent,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for txt_file in sorted(body.parent.glob(f"{body.name}.*.uefi.ifr.txt")):
                content = txt_file.read_text(encoding="utf-8", errors="replace")
                if "VarStore Guid:" in content:
                    ifr_texts.append(content)

        if not ifr_texts:
            msg = "no UEFI IFR form packages found in firmware image."
            raise UefiToolError(msg)
        return ifr_texts


def load_efivars(efivars_dir: Path) -> EfiVars:
    """Read readable UEFI variable payloads with the 4-byte attribute header stripped."""
    if not efivars_dir.is_dir():
        msg = f"efivars directory not found: {efivars_dir}"
        raise UefiToolError(msg)

    by_id: dict[VarId, bytes] = {}
    by_name: dict[str, bytes] = {}
    for entry in efivars_dir.iterdir():
        parts = entry.name.rsplit("-", 5)
        if len(parts) != 6:
            continue
        var = VarId(parts[0], "-".join(parts[1:]).lower())
        try:
            raw = entry.read_bytes()
        except OSError:
            continue
        if len(raw) < ATTRIBUTE_HEADER_SIZE:
            continue
        payload = raw[ATTRIBUTE_HEADER_SIZE:]
        by_id[var] = payload
        by_name[var.name] = payload
    return EfiVars(by_id=by_id, by_name=by_name)


def collect_varstores(txt: str) -> dict[int, VarId]:
    varstores: dict[int, VarId] = {}
    for m in VARSTORE_RE.finditer(txt):
        varstores.setdefault(int(m.group(2), 16), VarId(m.group(4), m.group(1).lower()))
    return varstores


def parse_varref(text: str, varstores: dict[int, VarId]) -> tuple[VarId, int, int] | None:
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
    if payload is None or offset + nbytes > len(payload):
        return None
    return int.from_bytes(payload[offset : offset + nbytes], "little")


def describe_value(kind: str, raw_val: int | None, opts: list[Option]) -> str:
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
    out = [node]
    for child in node.children:
        out.extend(flatten_expr(child))
    return out


def eval_binary_op(op: str, a: int | None, b: int | None) -> int | None:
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


def eval_question_expr(node: IfrNode, ctx: IfrContext) -> int | None:
    def qval(qid: int) -> int | None:
        qref = ctx.qmap.get(qid)
        return None if qref is None else read_value(ctx.efivars.payload(qref.var), qref.offset, qref.nbytes)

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
    elif op in QUESTION_EXPR_OPS:
        stack.append(eval_question_expr(node, ctx))
    elif op in UNARY_OPS:
        if not stack:
            return False
        a = stack.pop()
        stack.append(None if a is None else (int(not a) if op == "Not" else ~a))
    elif op == "Conditional":
        if len(stack) < 3:
            return False
        c, b, a = stack.pop(), stack.pop(), stack.pop()
        stack.append(None if a is None else (b if a else c))
    elif op in BINARY_VALUE_OPS or op in LOGICAL_OPS:
        if len(stack) < 2:
            return False
        b, a = stack.pop(), stack.pop()
        stack.append(eval_binary_op(op, a, b))
    else:
        return False
    return True


def eval_expr_node(expr_root: IfrNode, ctx: IfrContext) -> bool | None:
    stack: list[int | None] = []
    for node in flatten_expr(expr_root):
        if not eval_expr_step(node, stack, ctx):
            return None
    return bool(stack[0]) if (len(stack) == 1 and stack[0] is not None) else None


def combine_visibility(current: Visibility, suppressed: bool | None) -> Visibility:
    if current == "hidden" or suppressed is True:
        return "hidden"
    if current == "unknown" or suppressed is None:
        return "unknown"
    return "visible"


def combine_grayout(current: GrayOutState, cond: bool | None) -> GrayOutState:
    if current == "yes" or cond is True:
        return "yes"
    if current == "unknown" or cond is None:
        return "unknown"
    return "no"


def collect_option_nodes(nodes: list[IfrNode], ctx: IfrContext) -> list[IfrNode]:
    """Collect active OneOfOption nodes, skipping options inside SuppressIf/DisableIf blocks that evaluate True."""
    found: list[IfrNode] = []
    for node in nodes:
        if node.op == "OneOfOption":
            found.append(node)
        elif node.op in CONDITION_OPS:
            has_expr = bool(node.children) and node.children[0].op in EXPRESSION_OPS
            body = node.children[1:] if has_expr else node.children
            if node.op in {"SuppressIf", "DisableIf"} and has_expr and eval_expr_node(node.children[0], ctx) is True:
                continue
            found.extend(collect_option_nodes(body, ctx))
    return found


def decode_question_node(
    node: IfrNode,
    ctx: IfrContext,
    path: list[str],
    visibility: Visibility,
    grayout: GrayOutState,
) -> Setting | None:
    varref = parse_varref(node.text, ctx.varstores)
    pm = PROMPT_RE.match(node.text)
    if varref is None or not pm:
        return None
    var, voff, bits = varref
    kind = pm.group(1)

    opts = [
        Option(mo.group(1), int(mo.group(2), 0))
        for child in collect_option_nodes(node.children, ctx)
        if (mo := OPTION_RE.match(child.text))
    ]
    raw_val = read_value(ctx.efivars.payload(var), voff, max(1, bits // 8))
    return Setting(
        variable=var.name,
        offset=voff,
        bits=bits,
        type=kind,
        prompt=pm.group(2),
        value=raw_val,
        value_text=describe_value(kind, raw_val, opts),
        options=opts,
        form_path=path,
        visibility=visibility,
        grayout=grayout,
    )


def walk_form_items(
    nodes: list[IfrNode],
    ctx: IfrContext,
    visibility: Visibility,
    grayout: GrayOutState,
) -> list[tuple[IfrNode, Visibility, GrayOutState]]:
    items: list[tuple[IfrNode, Visibility, GrayOutState]] = []
    for node in nodes:
        if node.op in CONDITION_OPS:
            has_expr = bool(node.children) and node.children[0].op in EXPRESSION_OPS
            cond = eval_expr_node(node.children[0], ctx) if has_expr else None
            body = node.children[1:] if has_expr else node.children
            if node.op in {"SuppressIf", "DisableIf"}:
                items.extend(walk_form_items(body, ctx, combine_visibility(visibility, cond), grayout))
            else:
                items.extend(walk_form_items(body, ctx, visibility, combine_grayout(grayout, cond)))
        elif node.op in ITEM_OPS:
            items.append((node, visibility, grayout))
    return items


def index_forms(nodes: list[IfrNode]) -> dict[int, tuple[str, IfrNode]]:
    forms: dict[int, tuple[str, IfrNode]] = {}
    for node in nodes:
        if node.op == "Form" and (fm := FORM_RE.match(node.text)):
            forms[int(fm.group(1), 16)] = (fm.group(2), node)
        elif node.op in CONDITION_OPS:
            forms.update(index_forms(node.children))
    return forms


def record_setting(rows: dict[SettingKey, Setting], setting: Setting | None) -> None:
    if setting is None:
        return
    key = SettingKey(setting.variable, setting.offset, setting.prompt)
    existing = rows.get(key)
    if existing is None or state_rank(setting.visibility, setting.grayout) > state_rank(
        existing.visibility, existing.grayout
    ):
        rows[key] = setting


def collect_orphan_forms(
    forms: dict[int, tuple[str, IfrNode]],
    visited: set[int],
    root_title: str,
    ctx: IfrContext,
    rows: dict[SettingKey, Setting],
) -> None:
    for fid, (title, node) in forms.items():
        if fid in visited:
            continue
        path = [root_title, ORPHAN_TAB, title]
        for item, _, gray in walk_form_items(node.children, ctx, "hidden", "no"):
            if item.op != "Ref":
                record_setting(rows, decode_question_node(item, ctx, path, "hidden", gray))


def collect_formset(formset: IfrNode, ctx: IfrContext, rows: dict[SettingKey, Setting]) -> None:
    """Single-pass BFS from the FormSet's root form, preferring visible and non-grayed paths."""
    forms = index_forms(formset.children)
    root_fid = next(iter(forms), None)
    if root_fid is None:
        return

    best_rank: dict[int, tuple[int, int]] = {root_fid: state_rank("visible", "no")}
    queue: deque[tuple[int, list[str], Visibility, GrayOutState]] = deque(
        [(root_fid, [forms[root_fid][0]], "visible", "no")]
    )
    while queue:
        fid, path, form_vis, form_gray = queue.popleft()
        if state_rank(form_vis, form_gray) < best_rank[fid]:
            continue
        for item, vis, gray in walk_form_items(forms[fid][1].children, ctx, form_vis, form_gray):
            if item.op != "Ref":
                record_setting(rows, decode_question_node(item, ctx, path, vis, gray))
                continue
            rm = REF_FORM_RE.match(item.text)
            if not rm:
                continue
            target_fid = int(rm.group(2), 16)
            if target_fid not in forms:
                continue
            rank = state_rank(vis, gray)
            if target_fid not in best_rank or rank > best_rank[target_fid]:
                best_rank[target_fid] = rank
                target_title = forms[target_fid][0] or rm.group(1)
                queue.append((target_fid, [*path, target_title], vis, gray))

    collect_orphan_forms(forms, set(best_rank), forms[root_fid][0], ctx, rows)


def decode_all_settings(ifr_texts: list[str], efivars: EfiVars) -> list[Setting]:
    rows: dict[SettingKey, Setting] = {}
    for txt in ifr_texts:
        varstores = collect_varstores(txt)
        roots = parse_ifr_tree(txt)
        ctx = IfrContext(varstores=varstores, qmap=index_questions(roots, varstores), efivars=efivars)
        for formset in roots:
            if formset.op == "FormSet":
                collect_formset(formset, ctx, rows)
    return list(rows.values())


def parse_csv_items(values: list[str], allowed: frozenset[str] | None, flag: str) -> set[str]:
    items = {part.strip().casefold() for v in values for part in v.split(",") if part.strip()}
    if allowed is not None:
        invalid = sorted(items - allowed)
        if invalid:
            msg = f"invalid value(s) for {flag}: {', '.join(invalid)} (choose from {', '.join(sorted(allowed))})"
            raise UefiToolError(msg)
    return items


def filter_settings(
    rows: list[Setting],
    include: set[str],
    exclude: set[str],
    tabs: set[str],
    search: str | None,
) -> list[Setting]:
    if "all" in include:
        include = include | {"hidden", "missing"}
    needle = search.casefold() if search else None

    result: list[Setting] = []
    for row in rows:
        if row.visibility == "hidden" and "hidden" not in include:
            continue
        if row.value is None and "missing" not in include:
            continue
        if row.visibility == "unknown" and "unknown" in exclude:
            continue
        if row.grayout == "yes" and "grayout" in exclude:
            continue
        if tabs and (row.top_tab or "").casefold() not in tabs:
            continue
        if needle and needle not in row.prompt.casefold() and not any(needle in p.casefold() for p in row.form_path):
            continue
        result.append(row)
    return result


def format_setting_line(row: Setting) -> str:
    val = row.value_text or (str(row.value) if row.value is not None else "(missing)")
    tags: list[str] = []
    if row.visibility == "hidden":
        tags.append("[H]")
    elif row.visibility == "unknown":
        tags.append("[U]")
    if row.grayout == "yes":
        tags.append("[G]")
    if row.value is None:
        tags.append("[M]")
    suffix = f" {''.join(tags)}" if tags else ""
    return f"{row.prompt} = {val}{suffix}"


def format_tree(rows: list[Setting]) -> str:
    root = TreeNode()
    for row in rows:
        cur = root
        for segment in row.form_path:
            cur = cur.children.setdefault(segment or "(unnamed)", TreeNode())
        cur.settings.append(row)

    lines: list[str] = [TREE_LEGEND]

    def render(node: TreeNode, depth: int) -> None:
        indent = "  " * depth
        lines.extend(f"{indent}{format_setting_line(s)}" for s in node.settings)
        for name, child in node.children.items():
            lines.append(f"{indent}{name}")
            render(child, depth + 1)

    render(root, 0)
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Decode current Linux UEFI settings from a firmware binary.",
    )
    parser.add_argument("firmware", type=Path, help="Path to BIOS/UEFI firmware binary (e.g. E7E03IMS.1I0)")
    parser.add_argument(
        "-f", "--format", choices=("json", "tree"), default="json", help="Output format (default: json)"
    )
    parser.add_argument("-o", "--output", type=Path, help="Write output to file (default: stdout)")
    parser.add_argument(
        "--tabs",
        action="append",
        default=[],
        metavar="NAMES",
        help="Filter by top-level BIOS tab(s), comma-separated or repeatable (e.g. Settings,Overclocking)",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="ITEMS",
        help="Include extra categories: hidden, missing, all (comma-separated or repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="ITEMS",
        help="Exclude categories: unknown, grayout (comma-separated or repeatable)",
    )
    parser.add_argument("-a", "--all", action="store_true", help="Shortcut for --include hidden")
    parser.add_argument("--search", metavar="TEXT", help="Case-insensitive substring match on prompt or menu path")
    parser.add_argument("--efivars", type=Path, default=EFIVARS_DIR, help="Path to efivars directory")
    return parser


def run(args: argparse.Namespace) -> None:
    if not args.firmware.is_file():
        msg = f"firmware file not found: {args.firmware}"
        raise UefiToolError(msg)

    include = parse_csv_items(args.include, INCLUDE_CHOICES, "--include")
    if args.all:
        include.add("hidden")
    exclude = parse_csv_items(args.exclude, EXCLUDE_CHOICES, "--exclude")
    tabs = parse_csv_items(args.tabs, None, "--tabs")

    uefiextract = find_tool("uefiextract")
    ifrextractor = find_tool("ifrextractor")
    efivars = load_efivars(args.efivars)
    ifr_texts = extract_ifr_texts(args.firmware, uefiextract, ifrextractor)

    rows = filter_settings(decode_all_settings(ifr_texts, efivars), include, exclude, tabs, args.search)
    if args.format == "tree":
        out_text = format_tree(rows)
    else:
        ordered = sorted(rows, key=lambda s: (s.variable, s.offset))
        out_text = json.dumps([r.to_dict() for r in ordered], ensure_ascii=False, indent=2) + "\n"

    if args.output:
        args.output.write_text(out_text, encoding="utf-8")
        print(f"Wrote {len(rows)} settings to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(out_text)


def main() -> None:
    try:
        run(build_parser().parse_args())
    except UefiToolError as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
