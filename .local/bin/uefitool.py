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
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, TypedDict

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
OPTION_RE = re.compile(r'OneOfOption Option: "((?:[^"\\]|\\.)*)" Value: (0x[0-9A-Fa-f]+|\d+)')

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


class VarId(NamedTuple):
    """Identity of a UEFI variable: its name and vendor GUID (lowercase)."""

    name: str
    guid: str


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
    parser.add_argument("--uefiextract", help="Path to uefiextract binary")
    parser.add_argument("--ifrextractor", help="Path to ifrextractor binary")
    return parser


def main() -> None:
    args = build_parser().parse_args()

    if not args.firmware.is_file():
        sys.exit(f"Error: firmware file not found: {args.firmware}")

    uefiextract = find_tool("uefiextract", args.uefiextract)
    ifrextractor = find_tool("ifrextractor", args.ifrextractor)

    efivars = load_efivars(args.efivars)
    ifr_texts = extract_ifr_texts(args.firmware, uefiextract, ifrextractor, args.lang)
    rows = parse_and_decode(ifr_texts, efivars, include_missing=args.include_missing)

    out_text = json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(out_text, encoding="utf-8")
        print(f"Wrote {len(rows)} settings to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(out_text)


if __name__ == "__main__":
    main()
