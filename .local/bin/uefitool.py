#!/usr/bin/env python3
"""Decode current Linux UEFI settings (/sys/firmware/efi/efivars) using a firmware ROM binary.

The result is printed as JSON.

Requires:
  - uefiextract:
      sudo apt install uefitool-cli

  - ifrextractor (IFRExtractor-RS). Searched in PATH, ~/.local/bin, ~/.cargo/bin, and the script's directory.
      Option 1 (Recommended - prebuilt binary from GitHub Releases):
        Download `ifrextractor_<ver>_linux.zip` from
        https://github.com/LongSoft/IFRExtractor-RS/releases
        or via GitHub CLI:
          gh release download -R LongSoft/IFRExtractor-RS -p '*_linux.zip' -D /tmp
          unzip -o /tmp/ifrextractor_*_linux.zip -d ~/.local/bin
          chmod +x ~/.local/bin/ifrextractor

      Option 2 (Build from source with Rust/Cargo):
        cargo install --git https://github.com/LongSoft/IFRExtractor-RS
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple, NotRequired, TypedDict

EFIVARS_DIR = Path("/sys/firmware/efi/efivars")
ATTRIBUTE_HEADER_SIZE = 4  # each efivars file starts with a 4-byte attribute field
MAX_QUESTION_LENGTH = 6000

VARSTORE_RE = re.compile(
    r"VarStore Guid: ([0-9A-Fa-f-]+), VarStoreId: 0x([0-9A-Fa-f]+), "
    r'Size: 0x([0-9A-Fa-f]+), Name: "([^"]+)"'
)
QUESTION_START_RE = re.compile(r'(OneOf|CheckBox|Numeric) Prompt: "')
PROMPT_RE = re.compile(r'(OneOf|CheckBox|Numeric) Prompt: "((?:[^"\\]|\\.)*)"')
VARREF_RE = re.compile(
    r"VarStoreId: 0x([0-9A-Fa-f]+), VarOffset: 0x([0-9A-Fa-f]+), "
    r"Flags: \S+(?:, Size: (\d+))?"
)
QUESTION_ID_RE = re.compile(r"QuestionId: 0x([0-9A-Fa-f]+)")
OPTION_RE = re.compile(r'OneOfOption Option: "((?:[^"\\]|\\.)*)" Value: (0x[0-9A-Fa-f]+|\d+)')
FORM_RE = re.compile(r'Form FormId: 0x([0-9A-Fa-f]+), Title: "((?:[^"\\]|\\.)*)"')
REF_FORM_RE = re.compile(r'Ref Prompt: "((?:[^"\\]|\\.)*)".*?FormId: 0x([0-9A-Fa-f]+)')
EQ_ID_VAL_RE = re.compile(r"EqIdVal QuestionId: 0x([0-9A-Fa-f]+), Value: (0x[0-9A-Fa-f]+|\d+)")
EQ_ID_VAL_LIST_RE = re.compile(r"EqIdValList QuestionId: 0x([0-9A-Fa-f]+), Values: \[([^\]]*)\]")
QUESTION_REF1_RE = re.compile(r"QuestionRef1 QuestionId: 0x([0-9A-Fa-f]+)")
UINT_VAL_RE = re.compile(r"Uint(?:8|16|32|64) Value: (0x[0-9A-Fa-f]+|\d+)")

CONDITION_OPS = frozenset({"SuppressIf", "GrayOutIf", "DisableIf"})
ITEM_OPS = frozenset({"Ref", "OneOf", "CheckBox", "Numeric"})
ORPHAN_TAB = "(not linked from menu)"
EXPRESSION_OPS = frozenset(
    {
        "EqIdVal",
        "EqIdValList",
        "QuestionRef1",
        "Uint8",
        "Uint16",
        "Uint32",
        "Uint64",
        "True",
        "False",
        "Not",
        "And",
        "Or",
        "Equal",
        "NotEqual",
        "LessThan",
        "LessEqual",
        "GreaterThan",
        "GreaterEqual",
        "BitwiseAnd",
        "BitwiseOr",
        "BitwiseNot",
        "Conditional",
    }
)

INSTALL_HINTS = {
    "ifrextractor": (
        "\nGet a prebuilt binary from https://github.com/LongSoft/IFRExtractor-RS/releases\n"
        "  e.g. gh release download -R LongSoft/IFRExtractor-RS -p '*_linux.zip' -D /tmp\n"
        "       unzip -o /tmp/ifrextractor_*_linux.zip -d ~/.local/bin && chmod +x ~/.local/bin/ifrextractor\n"
        "Or build with Cargo:\n"
        "  cargo install --git https://github.com/LongSoft/IFRExtractor-RS"
    ),
    "uefiextract": "\nInstall with: sudo apt install uefitool-cli",
}

Visibility = Literal["visible", "unknown"]
GrayOutState = Literal["no", "yes", "unknown"]


class VarId(NamedTuple):
    """Identity of a UEFI variable: its name and vendor GUID (lowercase)."""

    name: str
    guid: str


class QuestionRef(NamedTuple):
    """Backing storage of an IFR QuestionId."""

    var: VarId
    offset: int
    nbytes: int


class Option(NamedTuple):
    """One selectable value of a OneOf question."""

    label: str
    value: int


class Setting(TypedDict):
    """One decoded BIOS setting, as written to the JSON output."""

    variable: str
    offset: str
    bits: int
    type: str
    prompt: str
    value: int | None
    value_text: str
    options: list[Option]
    form_path: NotRequired[list[str]]
    visibility: NotRequired[Visibility]
    grayout: NotRequired[GrayOutState]


class SettingKey(NamedTuple):
    """Identity of a setting, used to drop duplicates across IFR packages."""

    variable: str
    offset: int
    prompt: str


@dataclass(frozen=True)
class EfiVars:
    """Readable UEFI variable payloads (attribute header already stripped)."""

    by_id: dict[VarId, bytes]
    by_name: dict[str, bytes]

    def payload(self, var: VarId) -> bytes | None:
        """Return the payload for var, falling back to a lookup by name alone."""
        payload = self.by_id.get(var)
        if payload is None:
            payload = self.by_name.get(var.name)
        return payload


@dataclass
class IfrNode:
    """One indented opcode line in IFRExtractor-RS text output and its nested children."""

    op: str
    text: str
    children: list[IfrNode] = field(default_factory=list)


@dataclass(frozen=True)
class FilterOptions:
    """Options controlling reachability and condition filtering in the default (visible-only) mode."""

    exclude_unknown: bool = False
    exclude_grayout: bool = False


def find_tool(name: str, explicit: str | None = None) -> str:
    """Return the path of an executable tool, or exit with an install hint."""
    if explicit:
        path = Path(explicit)
        if path.is_file() and os.access(path, os.X_OK):
            return explicit
        sys.exit(f"Error: tool not executable: {explicit}")

    found = shutil.which(name)
    if found:
        return found

    candidates = (
        Path.home() / ".local" / "bin" / name,
        Path.home() / ".cargo" / "bin" / name,
        Path(__file__).resolve().parent / name,
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    hint = INSTALL_HINTS.get(name, "")
    sys.exit(f"Error: required tool '{name}' not found in PATH, ~/.local/bin/, or ~/.cargo/bin/{hint}")


def extract_ifr_texts(fw_path: Path, uefiextract: str, ifrextractor: str, lang: str) -> list[str]:
    """Dump the firmware image and return the IFR text of every Setup form package found."""
    with tempfile.TemporaryDirectory(prefix="uefi_dump_") as tmpdir:
        tmp = Path(tmpdir)
        fw_copy = tmp / fw_path.name
        shutil.copy2(fw_path, fw_copy)

        # S603: arguments are a fixed argv list (no shell), and the tool path is user-chosen on purpose.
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
            sys.exit(f"Error: uefiextract failed:\n{proc.stderr}")

        # Prefer *Setup PE32 sections (where AMI/MSI store the main HII forms).
        candidates = sorted(dump_dir.glob("**/*Setup/1 PE32 image section/body.bin"))
        if not candidates:
            candidates = sorted(dump_dir.glob("**/PE32 image section/body.bin"))

        ifr_texts: list[str] = []
        for body in candidates:
            subprocess.run(  # noqa: S603
                [ifrextractor, str(body), "lang", lang],
                check=False,
                cwd=body.parent,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for txt_file in sorted(body.parent.glob(f"{body.name}.*.uefi.ifr.txt")):
                content = txt_file.read_text(encoding="utf-8", errors="replace")
                if 'Name: "Setup"' in content or "VarStore Guid:" in content:
                    ifr_texts.append(content)

        if not ifr_texts:
            sys.exit("Error: no UEFI IFR form packages found in firmware image.")
        return ifr_texts


def load_efivars(efivars_dir: Path) -> EfiVars:
    """Read current UEFI variable payloads.

    Variables that cannot be read (typically root-only) are skipped.
    """
    by_id: dict[VarId, bytes] = {}
    by_name: dict[str, bytes] = {}
    if not efivars_dir.is_dir():
        sys.exit(f"Error: efivars directory not found: {efivars_dir}")

    for entry in efivars_dir.iterdir():
        parts = entry.name.rsplit("-", 5)
        if len(parts) != 6:
            continue
        var = VarId(parts[0], "-".join(parts[1:]).lower())
        try:
            raw = entry.read_bytes()
        except PermissionError:
            continue
        if len(raw) < ATTRIBUTE_HEADER_SIZE:
            continue
        payload = raw[ATTRIBUTE_HEADER_SIZE:]
        by_id[var] = payload
        by_name[var.name] = payload
    return EfiVars(by_id=by_id, by_name=by_name)


def collect_varstores(txt: str) -> dict[int, VarId]:
    """Map each IFR VarStoreId to the UEFI variable it refers to."""
    varstores: dict[int, VarId] = {}
    for m in VARSTORE_RE.finditer(txt):
        vsid = int(m.group(2), 16)
        varstores.setdefault(vsid, VarId(m.group(4), m.group(1).lower()))
    return varstores


def parse_options(segment: str) -> list[Option]:
    """Extract the OneOf options that follow a question."""
    opts: list[Option] = []
    for line in segment.split("\n")[1:]:
        s = line.strip()
        if s.startswith("End"):
            break
        mo = OPTION_RE.match(s)
        if mo:
            opts.append(Option(mo.group(1), int(mo.group(2), 0)))
    return opts


def read_value(payload: bytes | None, offset: int, nbytes: int) -> int | None:
    """Read a little-endian unsigned integer from an efivar payload, or None if out of range."""
    if payload is None or offset + nbytes > len(payload):
        return None
    return int.from_bytes(payload[offset : offset + nbytes], "little")


def describe_value(kind: str, raw_val: int | None, opts: list[Option]) -> str:
    """Return the human-readable label for a raw value (empty if unknown)."""
    if raw_val is None:
        return ""
    if kind == "CheckBox" and not opts:
        return "Enabled" if raw_val else "Disabled"
    for opt in opts:
        if opt.value == raw_val:
            return opt.label
    return ""


def decode_question(
    segment: str,
    varstores: dict[int, VarId],
    efivars: EfiVars,
    include_missing: bool,
) -> Setting | None:
    """Turn one question segment of IFR text into a setting, or None if not applicable."""
    v = VARREF_RE.search(segment)
    pr = PROMPT_RE.match(segment)
    if not v or not pr:
        return None

    vsid = int(v.group(1), 16)
    if vsid not in varstores:
        return None
    var = varstores[vsid]
    voff = int(v.group(2), 16)
    bits = int(v.group(3)) if v.group(3) else 8

    kind = pr.group(1)
    opts = parse_options(segment)
    raw_val = read_value(efivars.payload(var), voff, max(1, bits // 8))
    if raw_val is None and not include_missing:
        return None

    return Setting(
        variable=var.name,
        offset=f"0x{voff:04x}",
        bits=bits,
        type=kind,
        prompt=pr.group(2),
        value=raw_val,
        value_text=describe_value(kind, raw_val, opts),
        options=opts,
    )


def parse_and_decode(ifr_texts: list[str], efivars: EfiVars, include_missing: bool = False) -> list[Setting]:
    """Decode every question in the IFR texts, de-duplicated and sorted by variable and offset."""
    rows: dict[SettingKey, Setting] = {}

    for txt in ifr_texts:
        varstores = collect_varstores(txt)
        starts = list(QUESTION_START_RE.finditer(txt))
        for i, m in enumerate(starts):
            end = starts[i + 1].start() if i + 1 < len(starts) else len(txt)
            segment = txt[m.start() : min(end, m.start() + MAX_QUESTION_LENGTH)]

            setting = decode_question(segment, varstores, efivars, include_missing)
            if setting is None:
                continue
            key = SettingKey(setting["variable"], int(setting["offset"], 16), setting["prompt"])
            rows.setdefault(key, setting)

    return sorted(rows.values(), key=lambda s: (s["variable"], int(s["offset"], 16)))


def parse_ifr_tree(txt: str) -> list[IfrNode]:
    """Parse tab-indented IFRExtractor-RS output into a forest of IfrNodes."""
    joined_lines: list[tuple[int, str]] = []
    for raw_line in txt.splitlines():
        if raw_line.startswith(("\t", "FormSet ", "End")):
            depth = len(raw_line) - len(raw_line.lstrip("\t"))
            text = raw_line[depth:].strip()
            if text:
                joined_lines.append((depth, text))
        elif joined_lines:
            prev_depth, prev_text = joined_lines[-1]
            joined_lines[-1] = (prev_depth, f"{prev_text} {raw_line.strip()}")

    roots: list[IfrNode] = []
    stack: list[tuple[int, IfrNode]] = []
    for depth, text in joined_lines:
        op = text.split(maxsplit=1)[0]
        if op == "End":
            while stack and stack[-1][0] >= depth:
                stack.pop()
            continue
        node = IfrNode(op=op, text=text)
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if stack:
            stack[-1][1].children.append(node)
        else:
            roots.append(node)
        stack.append((depth, node))
    return roots


def index_questions(nodes: list[IfrNode], varstores: dict[int, VarId]) -> dict[int, QuestionRef]:
    """Map every IFR QuestionId to its backing UEFI variable, offset, and byte width."""
    qmap: dict[int, QuestionRef] = {}
    stack = list(nodes)
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.op not in {"OneOf", "CheckBox", "Numeric", "String", "Password", "OrderedList"}:
            continue
        qm = QUESTION_ID_RE.search(node.text)
        vm = VARREF_RE.search(node.text)
        if not qm or not vm:
            continue
        vsid = int(vm.group(1), 16)
        if vsid not in varstores:
            continue
        bits = int(vm.group(3)) if vm.group(3) else 8
        qmap.setdefault(
            int(qm.group(1), 16),
            QuestionRef(varstores[vsid], int(vm.group(2), 16), max(1, bits // 8)),
        )
    return qmap


def flatten_expr(node: IfrNode) -> list[IfrNode]:
    """Flatten a compound RPN expression node into its sequence of expression opcodes."""
    out = [node]
    for child in node.children:
        out.extend(flatten_expr(child))
    return out


def eval_binary_op(op: str, a: int | None, b: int | None) -> int | None:
    """Evaluate a binary IFR expression operator using 3-valued logic."""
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
    ops = {
        "Equal": int(a == b),
        "NotEqual": int(a != b),
        "LessThan": int(a < b),
        "LessEqual": int(a <= b),
        "GreaterThan": int(a > b),
        "GreaterEqual": int(a >= b),
        "BitwiseAnd": a & b,
        "BitwiseOr": a | b,
    }
    return ops.get(op)


@dataclass(frozen=True)
class EvalContext:
    """Shared lookup tables and filter options for evaluating IFR visibility."""

    varstores: dict[int, VarId]
    qmap: dict[int, QuestionRef]
    efivars: EfiVars
    include_missing: bool
    opts: FilterOptions


BINARY_OPS = frozenset(
    {
        "And",
        "Or",
        "Equal",
        "NotEqual",
        "LessThan",
        "LessEqual",
        "GreaterThan",
        "GreaterEqual",
        "BitwiseAnd",
        "BitwiseOr",
    }
)


def eval_expr_step(node: IfrNode, stack: list[int | None], ctx: EvalContext) -> None:
    """Apply one RPN expression opcode node to the evaluation stack."""
    op = node.op
    if op in {"True", "False"}:
        stack.append(1 if op == "True" else 0)
    elif op in {"Uint8", "Uint16", "Uint32", "Uint64"}:
        um = UINT_VAL_RE.match(node.text)
        stack.append(int(um.group(1), 0) if um else None)
    elif op in {"QuestionRef1", "EqIdVal", "EqIdValList"}:
        stack.append(eval_question_expr(node, ctx))
    elif op in {"Not", "BitwiseNot"}:
        a = stack.pop() if stack else None
        stack.append(None if a is None else (int(not a) if op == "Not" else ~a))
    elif op == "Conditional":
        c = stack.pop() if stack else None
        b = stack.pop() if stack else None
        a = stack.pop() if stack else None
        stack.append(None if a is None else (b if a else c))
    elif op in BINARY_OPS:
        b = stack.pop() if stack else None
        a = stack.pop() if stack else None
        stack.append(eval_binary_op(op, a, b))
    else:
        stack.append(None)


def eval_question_expr(node: IfrNode, ctx: EvalContext) -> int | None:
    """Evaluate QuestionRef1, EqIdVal, or EqIdValList against current efivars."""

    def qval(qid: int) -> int | None:
        qref = ctx.qmap.get(qid)
        if qref is None:
            return None
        return read_value(ctx.efivars.payload(qref.var), qref.offset, qref.nbytes)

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


def eval_expr_node(expr_root: IfrNode, ctx: EvalContext) -> bool | None:
    """Evaluate an IFR RPN condition expression. Returns True, False, or None (unknown)."""
    stack: list[int | None] = []
    for node in flatten_expr(expr_root):
        eval_expr_step(node, stack, ctx)
    if not stack or stack[-1] is None:
        return None
    return bool(stack[-1])


def combine_grayout(current: GrayOutState, cond: bool | None) -> GrayOutState:
    """Combine enclosing GrayOutIf state with a nested GrayOutIf condition."""
    if current == "yes" or cond is True:
        return "yes"
    if current == "unknown" or cond is None:
        return "unknown"
    return "no"


def collect_option_nodes(nodes: list[IfrNode]) -> list[IfrNode]:
    """Return OneOfOption nodes in text order, including ones nested inside SuppressIf/GrayOutIf blocks."""
    found: list[IfrNode] = []
    for node in nodes:
        if node.op == "OneOfOption":
            found.append(node)
        elif node.op in CONDITION_OPS:
            found.extend(collect_option_nodes(node.children))
    return found


def decode_question_node(
    node: IfrNode,
    varstores: dict[int, VarId],
    efivars: EfiVars,
    include_missing: bool,
) -> Setting | None:
    """Decode a OneOf/CheckBox/Numeric IfrNode into a Setting."""
    vm = VARREF_RE.search(node.text)
    pm = PROMPT_RE.match(node.text)
    if not vm or not pm:
        return None
    vsid = int(vm.group(1), 16)
    if vsid not in varstores:
        return None
    var = varstores[vsid]
    voff = int(vm.group(2), 16)
    bits = int(vm.group(3)) if vm.group(3) else 8
    kind = pm.group(1)

    opts: list[Option] = []
    for child in collect_option_nodes(node.children):
        mo = OPTION_RE.match(child.text)
        if mo:
            opts.append(Option(mo.group(1), int(mo.group(2), 0)))

    raw_val = read_value(efivars.payload(var), voff, max(1, bits // 8))
    if raw_val is None and not include_missing:
        return None

    return Setting(
        variable=var.name,
        offset=f"0x{voff:04x}",
        bits=bits,
        type=kind,
        prompt=pm.group(2),
        value=raw_val,
        value_text=describe_value(kind, raw_val, opts),
        options=opts,
    )


def walk_form_items(
    nodes: list[IfrNode],
    ctx: EvalContext,
    visibility: Visibility,
    grayout: GrayOutState,
) -> list[tuple[IfrNode, Visibility, GrayOutState]]:
    """Collect visible Ref and question nodes inside a form, evaluating SuppressIf/GrayOutIf."""
    items: list[tuple[IfrNode, Visibility, GrayOutState]] = []
    for node in nodes:
        if node.op in CONDITION_OPS:
            if not node.children or node.children[0].op not in EXPRESSION_OPS:
                continue
            cond = eval_expr_node(node.children[0], ctx)
            body = node.children[1:]
            if node.op in {"SuppressIf", "DisableIf"}:
                if cond is True:
                    continue
                next_vis: Visibility = "unknown" if (visibility == "unknown" or cond is None) else "visible"
                if next_vis == "unknown" and ctx.opts.exclude_unknown:
                    continue
                items.extend(walk_form_items(body, ctx, next_vis, grayout))
            else:
                next_gray = combine_grayout(grayout, cond)
                items.extend(walk_form_items(body, ctx, visibility, next_gray))
        elif node.op in {"Ref", "OneOf", "CheckBox", "Numeric"}:
            items.append((node, visibility, grayout))
    return items


def index_forms(formset: IfrNode) -> tuple[dict[int, tuple[str, IfrNode]], int | None]:
    """Return (form_id -> (title, node), root_form_id) for one FormSet."""
    forms: dict[int, tuple[str, IfrNode]] = {}
    root_form_id: int | None = None
    for child in formset.children:
        if child.op != "Form":
            continue
        fm = FORM_RE.match(child.text)
        if not fm:
            continue
        fid = int(fm.group(1), 16)
        forms[fid] = (fm.group(2), child)
        if root_form_id is None:
            root_form_id = fid
    return forms, root_form_id


def collect_formset_visible(formset: IfrNode, ctx: EvalContext, rows: dict[SettingKey, Setting]) -> None:
    """BFS from a FormSet's root form along visible Ref edges and record decoded settings."""
    forms, root_form_id = index_forms(formset)
    if root_form_id is None:
        return

    visited: set[int] = {root_form_id}
    queue: deque[tuple[int, list[str], Visibility, GrayOutState]] = deque(
        [(root_form_id, [forms[root_form_id][0]], "visible", "no")]
    )

    while queue:
        fid, path, form_vis, form_gray = queue.popleft()
        _, form_node = forms[fid]
        for item, vis, gray in walk_form_items(form_node.children, ctx, form_vis, form_gray):
            if item.op == "Ref":
                rm = REF_FORM_RE.match(item.text)
                if not rm:
                    continue
                target_fid = int(rm.group(2), 16)
                if target_fid in forms and target_fid not in visited:
                    visited.add(target_fid)
                    target_title = forms[target_fid][0] or rm.group(1)
                    queue.append((target_fid, [*path, target_title], vis, gray))
                continue
            if ctx.opts.exclude_grayout and gray == "yes":
                continue
            setting = decode_question_node(item, ctx.varstores, ctx.efivars, ctx.include_missing)
            if setting is None:
                continue
            setting["form_path"] = path
            setting["visibility"] = vis
            setting["grayout"] = gray
            key = SettingKey(setting["variable"], int(setting["offset"], 16), setting["prompt"])
            rows.setdefault(key, setting)


def walk_all_items(nodes: list[IfrNode]) -> list[IfrNode]:
    """Collect every Ref and question node under nodes, ignoring SuppressIf/GrayOutIf conditions."""
    items: list[IfrNode] = []
    for node in nodes:
        if node.op in CONDITION_OPS:
            has_expr = bool(node.children) and node.children[0].op in EXPRESSION_OPS
            items.extend(walk_all_items(node.children[1:] if has_expr else node.children))
        elif node.op in ITEM_OPS:
            items.append(node)
    return items


def add_setting(item: IfrNode, path: list[str], ctx: EvalContext, rows: dict[SettingKey, Setting]) -> None:
    """Decode one question node and record it under path, keeping the first occurrence."""
    setting = decode_question_node(item, ctx.varstores, ctx.efivars, ctx.include_missing)
    if setting is None:
        return
    setting["form_path"] = path
    key = SettingKey(setting["variable"], int(setting["offset"], 16), setting["prompt"])
    rows.setdefault(key, setting)


def walk_menu_paths(
    forms: dict[int, tuple[str, IfrNode]],
    root_form_id: int,
    ctx: EvalContext,
    rows: dict[SettingKey, Setting],
) -> tuple[list[str], set[int]]:
    """BFS from the root form along Ref edges, decoding settings with their menu path.

    Returns the top-level tab titles (children of the root form) and the set of forms reached.
    """
    tabs: list[str] = []
    visited: set[int] = {root_form_id}
    queue: deque[tuple[int, list[str]]] = deque([(root_form_id, [forms[root_form_id][0]])])
    while queue:
        fid, path = queue.popleft()
        for item in walk_all_items(forms[fid][1].children):
            if item.op != "Ref":
                add_setting(item, path, ctx, rows)
                continue
            rm = REF_FORM_RE.match(item.text)
            if not rm:
                continue
            target_fid = int(rm.group(2), 16)
            if target_fid not in forms or target_fid in visited:
                continue
            visited.add(target_fid)
            target_title = forms[target_fid][0] or rm.group(1)
            if fid == root_form_id:
                tabs.append(target_title)
            queue.append((target_fid, [*path, target_title]))
    return tabs, visited


def index_all_forms(nodes: list[IfrNode], out: dict[int, tuple[str, IfrNode]]) -> dict[int, tuple[str, IfrNode]]:
    """Index every Form under nodes, including Forms nested inside SuppressIf/GrayOutIf blocks."""
    for node in nodes:
        if node.op == "Form":
            fm = FORM_RE.match(node.text)
            if fm:
                out[int(fm.group(1), 16)] = (fm.group(2), node)
        elif node.op in CONDITION_OPS:
            index_all_forms(node.children, out)
    return out


def collect_formset_all(formset: IfrNode, ctx: EvalContext, rows: dict[SettingKey, Setting]) -> list[str]:
    """Decode every setting in a FormSet, labelled with the menu path that reaches it.

    Returns the top-level tab titles linked from the root form, in menu order.
    """
    _, root_form_id = index_forms(formset)
    if root_form_id is None:
        return []
    forms = index_all_forms(formset.children, {})

    tabs, visited = walk_menu_paths(forms, root_form_id, ctx, rows)

    # Forms that no Ref reaches from the root are not in the menu; keep their settings under a marker.
    root_title = forms[root_form_id][0]
    for fid, (title, node) in forms.items():
        if fid in visited:
            continue
        path = [root_title, ORPHAN_TAB, title]
        for item in walk_all_items(node.children):
            if item.op != "Ref":
                add_setting(item, path, ctx, rows)
    return tabs


def parse_and_decode_all(
    ifr_texts: list[str],
    efivars: EfiVars,
    include_missing: bool,
) -> tuple[list[Setting], list[str]]:
    """Decode every setting in the IFR with its menu path, and return the top-level tab titles."""
    rows: dict[SettingKey, Setting] = {}
    tabs: list[str] = []
    for txt in ifr_texts:
        varstores = collect_varstores(txt)
        roots = parse_ifr_tree(txt)
        ctx = EvalContext(
            varstores=varstores,
            qmap=index_questions(roots, varstores),
            efivars=efivars,
            include_missing=include_missing,
            opts=FilterOptions(),
        )
        for formset in roots:
            if formset.op == "FormSet":
                tabs.extend(collect_formset_all(formset, ctx, rows))

    ordered_tabs = list(dict.fromkeys(tabs))
    return sorted(rows.values(), key=lambda s: (s["variable"], int(s["offset"], 16))), ordered_tabs


def top_tab(row: Setting) -> str | None:
    """Return the top-level tab title of a setting, or None if it has no menu path."""
    path = row.get("form_path", [])
    return path[1] if len(path) > 1 else None


def print_tab_summary(tabs: list[str], visible: list[Setting], everything: list[Setting]) -> None:
    """Print one row per top-level tab with its visible and total setting counts."""
    names = [*tabs]
    if any(top_tab(row) == ORPHAN_TAB for row in everything):
        names.append(ORPHAN_TAB)
    width = max((len(name) for name in names), default=3)
    print(f"{'Tab':<{width}}  {'Visible':>7}  {'Total':>7}")
    for name in names:
        n_visible = sum(1 for row in visible if top_tab(row) == name)
        n_total = sum(1 for row in everything if top_tab(row) == name)
        print(f"{name:<{width}}  {n_visible:>7}  {n_total:>7}")


def parse_and_decode_visible(
    ifr_texts: list[str],
    efivars: EfiVars,
    include_missing: bool,
    opts: FilterOptions,
) -> list[Setting]:
    """Decode only settings reachable from root forms and not suppressed by SuppressIf."""
    rows: dict[SettingKey, Setting] = {}

    for txt in ifr_texts:
        varstores = collect_varstores(txt)
        roots = parse_ifr_tree(txt)
        ctx = EvalContext(
            varstores=varstores,
            qmap=index_questions(roots, varstores),
            efivars=efivars,
            include_missing=include_missing,
            opts=opts,
        )
        for formset in roots:
            if formset.op == "FormSet":
                collect_formset_visible(formset, ctx, rows)

    return sorted(rows.values(), key=lambda s: (s["variable"], int(s["offset"], 16)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract and decode current system UEFI settings as JSON using a firmware binary.",
        epilog=(
            "How to get ifrextractor:\n"
            "  1. Prebuilt binary (recommended): https://github.com/LongSoft/IFRExtractor-RS/releases\n"
            "     gh release download -R LongSoft/IFRExtractor-RS -p '*_linux.zip' -D /tmp\n"
            "     unzip -o /tmp/ifrextractor_*_linux.zip -d ~/.local/bin && chmod +x ~/.local/bin/ifrextractor\n"
            "  2. Build with Cargo:\n"
            "     cargo install --git https://github.com/LongSoft/IFRExtractor-RS"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("firmware", type=Path, help="Path to BIOS/UEFI firmware binary (e.g. E7E03IMS.1I0)")
    parser.add_argument("-o", "--output", type=Path, help="Output JSON file path (default: stdout)")
    parser.add_argument("--lang", default="en-US", help="HII string language (default: en-US)")
    parser.add_argument("--efivars", type=Path, default=EFIVARS_DIR, help="Path to efivars directory")
    parser.add_argument(
        "--include-missing",
        action="store_true",
        help="Include settings whose efivar is absent/unreadable",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Output every setting in the IFR, including ones hidden from the BIOS UI (default: visible only)",
    )
    parser.add_argument(
        "--exclude-unknown",
        action="store_true",
        help="Treat SuppressIf conditions that reference unreadable/volatile vars as hidden (default mode only)",
    )
    parser.add_argument(
        "--exclude-grayout",
        action="store_true",
        help="Also exclude settings grayed out by GrayOutIf (default mode only)",
    )
    parser.add_argument(
        "--tab",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "Only output settings under this top-level BIOS tab, e.g. Settings or Overclocking. "
            "Repeatable. Works with the default mode and with --all."
        ),
    )
    parser.add_argument(
        "--list-tabs",
        action="store_true",
        help="Print a table of all top-level BIOS tabs with visible and total setting counts, instead of JSON",
    )
    parser.add_argument("--uefiextract", help="Path to uefiextract binary")
    parser.add_argument("--ifrextractor", help="Path to ifrextractor binary")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if not args.firmware.is_file():
        sys.exit(f"Error: firmware file not found: {args.firmware}")

    uefiextract = find_tool("uefiextract", args.uefiextract)
    ifrextractor = find_tool("ifrextractor", args.ifrextractor)

    efivars = load_efivars(args.efivars)
    ifr_texts = extract_ifr_texts(args.firmware, uefiextract, ifrextractor, args.lang)
    if args.list_tabs:
        if args.all or args.tab or args.exclude_unknown or args.exclude_grayout or args.output:
            parser.error("--list-tabs cannot be combined with --all, --tab, --exclude-* or -o")
        visible_rows = parse_and_decode_visible(ifr_texts, efivars, args.include_missing, FilterOptions())
        all_rows, tab_titles = parse_and_decode_all(ifr_texts, efivars, args.include_missing)
        print_tab_summary(tab_titles, visible_rows, all_rows)
        return

    if args.all:
        if args.exclude_unknown or args.exclude_grayout:
            parser.error("--exclude-unknown and --exclude-grayout cannot be combined with --all")
        rows, _ = parse_and_decode_all(ifr_texts, efivars, args.include_missing)
    else:
        filter_opts = FilterOptions(
            exclude_unknown=args.exclude_unknown,
            exclude_grayout=args.exclude_grayout,
        )
        rows = parse_and_decode_visible(ifr_texts, efivars, args.include_missing, filter_opts)

    if args.tab:
        wanted = set(args.tab)
        rows = [row for row in rows if top_tab(row) in wanted]

    out_text = json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(out_text, encoding="utf-8")
        print(f"Wrote {len(rows)} settings to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(out_text)


if __name__ == "__main__":
    main()
