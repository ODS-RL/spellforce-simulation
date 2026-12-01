"""sfsave - inspect, compare, validate and edit SpellForce 1 character saves.

Usage::

    python -m sfengine.io.sfsave dump [SAVE ...] [--out DIR] [--json] [--hex]
    python -m sfengine.io.sfsave diff SAVE_A SAVE_B
    python -m sfengine.io.sfsave check [SAVE ...]
    python -m sfengine.io.sfsave roundtrip [SAVE ...]
    python -m sfengine.io.sfsave inject TEMPLATE -o OUT [--build BUILD.json]
        [--name NAME] [--level N] [--money GOLD SILVER COPPER] [--xp XP]
        [--keep-gear] [--no-grant] [--force] [--overwrite]

Relative SAVE names are also looked up in the directory named by the
``PATH_SFSAVES`` environment variable; with no SAVE arguments, ``dump``,
``check`` and ``roundtrip`` process every ``*.sav`` found there.
``inject`` never writes over its template.
"""

import argparse
import json
import os
import sys
import zlib

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ..core.models import CharacterBuild
from ..core.rules import RulesEngine
from . import sfproto1 as proto
from .savegame import (
    Savegame,
    SavegameFormatError,
    SavegameHandler,
    ability_name,
    build_from_avatar,
    missing_combat_abilities,
    orphaned_combat_abilities,
)

ENV_SAVES_DIR = "PATH_SFSAVES"
MIN_STRING_CHARS = 4


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def saves_dir() -> Path | None:
    value = os.environ.get(ENV_SAVES_DIR)
    return Path(value) if value else None


def resolve_save(name: str) -> Path:
    """Resolves a save path, falling back to the PATH_SFSAVES directory."""
    path = Path(name)
    if path.exists():
        return path
    base = saves_dir()
    if base is not None and (base / name).exists():
        return base / name
    raise FileNotFoundError(
        f"Savegame not found: {name}"
        + ("" if base else f" (set {ENV_SAVES_DIR} to search a saves folder)")
    )


def resolve_saves(names: Sequence[str]) -> list[Path]:
    if names:
        return [resolve_save(n) for n in names]
    base = saves_dir()
    if base is None:
        raise SystemExit(f"No saves given and {ENV_SAVES_DIR} is not set.")
    found = sorted(base.glob("*.sav"))
    if not found:
        raise SystemExit(f"No .sav files in {base}.")
    return found


# ---------------------------------------------------------------------------
# Field extraction (shared by dump / diff / json)
# ---------------------------------------------------------------------------


def avatar_fields(save: Savegame) -> list[tuple[int, str, Any]]:
    """(P-relative offset, field name, display value) for every field."""
    a = save.avatar
    rows: list[tuple[int, str, Any]] = [
        (0, "timestamp", f"{a.timestamp} ({a.saved_at:%Y-%m-%d %H:%M:%S} UTC)"),
        (4, "unk_004", a.unk_004.hex(" ")),
        (proto.OFF_LEVEL, "level", a.level),
        (proto.OFF_NAME, "name", a.name),
        (100, "unk_100", a.unk_100.hex(" ")),
    ]
    rows += [
        (proto.OFF_ATTRIBUTES + 2 * i, f"attr.{attr}", value)
        for i, (attr, value) in enumerate(
            zip(proto.ATTRIBUTE_ORDER, a.attributes)
        )
    ]
    rows += [
        (130, "resistances", a.resistances),
        (138, "speeds", a.speeds),
    ]
    for i, (school, sub, rank) in enumerate(a.abilities):
        if (school, sub, rank) == proto.EMPTY_ABILITY:
            value = "-"
        else:
            value = (
                f"{ability_name(school, sub) or '?'} {rank} ({school},{sub})"
            )
        rows.append((proto.OFF_ABILITIES + 3 * i, f"ability[{i}]", value))
    rows += [
        (174, "face_id", a.face_id),
        (proto.OFF_COPPER, "copper", a.copper),
        (proto.OFF_COPPER + 4, "silver", a.silver),
        (proto.OFF_COPPER + 8, "gold", a.gold),
        (188, "unk_188", a.unk_188.hex(" ")),
        (196, "unk_196", a.unk_196),
        (proto.OFF_EXPERIENCE, "experience", a.experience),
        (proto.OFF_SKILL_FREE, "skill_points_free", a.skill_points_free),
        (proto.OFF_STAT_FREE, "stat_points_free", a.stat_points_free),
        (208, "unk_208", a.unk_208.hex(" ")),
        (225, "list_version", a.list_version),
        (proto.OFF_RECORD_COUNT, "record_count", len(save.records)),
    ]
    return rows


def record_key(container: int, slot: int) -> str:
    name = proto.CONTAINER_NAMES.get(container, "")
    return f"0x{container:02X}{f' {name}' if name else ''} slot {slot}"


def to_json(save: Savegame, path: Path) -> dict[str, Any]:
    return {
        "file": str(path),
        "header": vars(save.header),
        "slot_label": save.slot_label,
        "save_path": save.save_path,
        "anchor": save.anchor,
        "avatar": {name: value for _, name, value in avatar_fields(save)},
        "records": [vars(r) for r in save.records],
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------


def utf16_strings(payload: bytes) -> Iterable[tuple[int, str]]:
    """Printable-ASCII UTF-16LE runs of at least MIN_STRING_CHARS chars."""
    i = 0
    while i < len(payload) - 1:
        j = i
        chars: list[str] = []
        while (
            j + 1 < len(payload)
            and payload[j + 1] == 0
            and 32 <= payload[j] <= 126
        ):
            chars.append(chr(payload[j]))
            j += 2
        if len(chars) >= MIN_STRING_CHARS:
            yield i, "".join(chars)
            i = j  # skip the run instead of re-reporting its suffixes
        else:
            i += 1


def hex_dump(data: bytes, base: int = 0) -> Iterable[str]:
    yield "Offset  | 00 01 02 03 04 05 06 07  08 09 0A 0B 0C 0D 0E 0F | ASCII"
    for row in range(0, len(data), 16):
        chunk = data[row : row + 16]
        left = " ".join(f"{b:02X}" for b in chunk[:8])
        right = " ".join(f"{b:02X}" for b in chunk[8:])
        text = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        yield f"0x{base + row:04X}  | {left:<23}  {right:<23} | {text}"


def render_dump(save: Savegame, path: Path, raw: bytes, with_hex: bool) -> str:
    h = save.header
    p = save.anchor
    payload = save.payload()
    version = proto.GAME_VERSIONS.get(h.game_version, "unknown")
    out = [
        "=" * 78,
        f"SPELLFORCE 1 SAVEGAME: {path.name}",
        "=" * 78,
        "",
        "--- Container header ---",
        f"magic            0x{h.magic:08X}",
        f"format/chunks    {h.format_version} / {h.chunk_count}",
        f"game version     0x{h.game_version:02X} (v{version})",
        f"reserved         {h.reserved}",
        f"file type id     {h.file_type}",
        f"chunk id / type  {h.chunk_id} / {h.chunk_type}",
        f"compressed       {h.compressed_size:,} B (file {len(raw):,} B)",
        f"decompressed     {h.decompressed_size:,} B",
        "",
        "--- Prefix ---",
        f"slot label  0x0000  [{len(save.slot_label)}] {save.slot_label!r}",
        f"save path   0x{4 + 2 * len(save.slot_label):04X}  "
        f"[{len(save.save_path)}] {save.save_path!r}",
        f"anchor P    0x{p:04X} ({p})",
        "",
        "--- Avatar (abs offset / P+rel) ---",
    ]
    out += [
        f"0x{p + rel:04X}  P+{rel:<3}  {name:<18} {value}"
        for rel, name, value in avatar_fields(save)
    ]

    out += [
        "",
        f"--- Records at 0x{save.records_offset:04X} ({len(save.records)}) ---",
    ]
    current: int | None = None
    for r in save.records:
        if r.container != current:
            current = r.container
            count = len(save.records_in(current))
            name = proto.CONTAINER_NAMES.get(current, "")
            out.append(f"[0x{current:02X}] {name} ({count})")
        extra = ""
        if r.container == proto.CONTAINER_EQUIPMENT:
            extra = f"  {proto.EQUIPMENT_SLOT_NAMES.get(r.slot, '?')}"
        if r.item_id in proto.COMBAT_ABILITIES:
            extra = f"  combat ability {proto.COMBAT_ABILITIES[r.item_id].name}"
        out.append(
            f"    slot {r.slot:>3}  id {r.item_id:>5} (0x{r.item_id:04X})  "
            f"qty {r.quantity}  tags {r.tag:02X}/{r.pad:02X}/{r.tag2:02X}{extra}"
        )

    out += ["", "--- UTF-16 strings ---"]
    out += [f"0x{off:04X}  {text!r}" for off, text in utf16_strings(payload)]
    if with_hex:
        out += ["", "--- Payload hex dump ---", *hex_dump(payload)]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_dump(args: argparse.Namespace) -> int:
    for path in resolve_saves(args.saves):
        raw = path.read_bytes()
        save = Savegame.from_bytes(raw)
        if args.json:
            text = json.dumps(to_json(save, path), indent=2, default=str) + "\n"
        else:
            text = render_dump(save, path, raw, args.hex)
        if args.out:
            out_dir = Path(args.out)
            out_dir.mkdir(parents=True, exist_ok=True)
            suffix = ".dump.json" if args.json else ".dump.txt"
            (out_dir / f"{path.stem}{suffix}").write_text(
                text, encoding="utf-8"
            )
            (out_dir / f"{path.stem}.payload.bin").write_bytes(save.payload())
            print(f"[+] {path.name} -> {out_dir}")
        else:
            sys.stdout.write(text)
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    path_a, path_b = resolve_save(args.a), resolve_save(args.b)
    a, b = Savegame.from_file(path_a), Savegame.from_file(path_b)
    print(f"A: {path_a.name}  (P=0x{a.anchor:X})")
    print(f"B: {path_b.name}  (P=0x{b.anchor:X})")

    print("\n--- Header ---")
    for key, va in vars(a.header).items():
        vb = getattr(b.header, key)
        if va != vb:
            print(f"  {key:<18} {va!r:>14} -> {vb!r}")

    print("\n--- Prefix / avatar fields ---")
    for name in ("slot_label", "save_path"):
        if getattr(a, name) != getattr(b, name):
            print(f"  {name:<18} {getattr(a, name)!r} -> {getattr(b, name)!r}")
    for (rel, name, va), (_, _, vb) in zip(avatar_fields(a), avatar_fields(b)):
        if va != vb:
            print(f"  P+{rel:<3} {name:<18} {va} -> {vb}")

    print("\n--- Avatar block bytes (P-relative) ---")
    block_a = a.avatar.pack(len(a.records))
    block_b = b.avatar.pack(len(b.records))
    changed = [i for i in range(len(block_a)) if block_a[i] != block_b[i]]
    print("  " + (" ".join(f"+{i}" for i in changed) or "identical"))

    print("\n--- Records ---")
    recs_a = {(r.container, r.slot): r for r in a.records}
    recs_b = {(r.container, r.slot): r for r in b.records}
    for key in sorted(recs_a.keys() | recs_b.keys()):
        ra, rb = recs_a.get(key), recs_b.get(key)
        label = record_key(*key)
        if ra is None:
            print(f"  + {label}: id {rb.item_id} qty {rb.quantity}")
        elif rb is None:
            print(f"  - {label}: id {ra.item_id} qty {ra.quantity}")
        elif ra != rb:
            print(f"  ~ {label}: {vars(ra)} -> {vars(rb)}")
    order_a = [r.container for r in a.records]
    order_b = [r.container for r in b.records]
    if sorted(order_a) == sorted(order_b) and order_a != order_b:
        print("  (same records, different container order)")
    return 0


def check_save(save: Savegame) -> list[str]:
    """Problems that may trigger "Player data is invalid"."""
    problems: list[str] = []
    build = build_from_avatar(save.avatar)
    report = RulesEngine.validate_build(build)
    problems += [f"{i.category}: {i.message}" for i in report.issues]
    # Spent + stored free points must equal the level budget (true for
    # every save the game wrote).
    a = save.avatar
    stat_total = report.stat_points_spent + a.stat_points_free
    skill_total = report.skill_points_spent + a.skill_points_free
    if stat_total != report.stat_points_budget:
        problems.append(
            f"FREE_POINTS: attributes spent {report.stat_points_spent} + "
            f"free {a.stat_points_free} != budget {report.stat_points_budget}"
        )
    if skill_total != report.skill_points_budget:
        problems.append(
            f"FREE_POINTS: skills spent {report.skill_points_spent} + "
            f"free {a.skill_points_free} != budget {report.skill_points_budget}"
        )
    for school, sub, rank in save.avatar.trained_abilities:
        if ability_name(school, sub) is None:
            problems.append(f"UNKNOWN_ABILITY: ({school}, {sub}) rank {rank}")
    for r in orphaned_combat_abilities(save, build):
        ability = proto.COMBAT_ABILITIES[r.item_id]
        where = proto.CONTAINER_NAMES[r.container]
        needs = " or ".join(f"{s} {rank}" for s, rank in ability.grants)
        problems.append(
            f"ORPHAN_ABILITY: {where} slot {r.slot} holds {ability.name} "
            f"({r.item_id}), which needs {needs}"
        )
    for item_id in missing_combat_abilities(save, build):
        problems.append(
            f"MISSING_ABILITY: spellbook lacks "
            f"{proto.COMBAT_ABILITIES[item_id].name} ({item_id})"
        )
    return problems


def cmd_check(args: argparse.Namespace) -> int:
    status = 0
    for path in resolve_saves(args.saves):
        save = Savegame.from_file(path)
        a = save.avatar
        problems = check_save(save)
        verdict = "OK" if not problems else f"{len(problems)} problem(s)"
        print(f"{path.name}: {a.name} L{a.level} - {verdict}")
        for problem in problems:
            print(f"    {problem}")
        status |= bool(problems)
    return status


def cmd_roundtrip(args: argparse.Namespace) -> int:
    status = 0
    for path in resolve_saves(args.saves):
        raw = path.read_bytes()
        try:
            save = Savegame.from_bytes(raw)
            payload_ok = save.payload() == zlib.decompress(raw[36:])
            file_ok = (
                Savegame.from_bytes(save.to_bytes()).payload() == save.payload()
            )
        except SavegameFormatError as e:
            print(f"FAIL {path.name}: {e}")
            status = 1
            continue
        ok = payload_ok and file_ok
        print(f"{'OK  ' if ok else 'FAIL'} {path.name}")
        status |= not ok
    return status


def cmd_inject(args: argparse.Namespace) -> int:
    template = resolve_save(args.template)
    out = Path(args.output)
    if out.resolve() == template.resolve():
        raise SystemExit("Refusing to overwrite the template save.")
    if out.exists() and not args.overwrite:
        raise SystemExit(f"{out} exists (use --overwrite to replace it).")

    save = Savegame.from_file(template)
    if args.build:
        data = json.loads(Path(args.build).read_text(encoding="utf-8"))
        build = CharacterBuild.from_dict(data)
    else:
        build = build_from_avatar(save.avatar)
    if args.level is not None:
        build.level = args.level

    report = RulesEngine.validate_build(build)
    if not report.is_valid:
        for issue in report.issues:
            print(f"    {issue.category}: {issue.message}")
        if not args.force:
            raise SystemExit(
                "Build violates game rules (use --force to inject)."
            )

    money = tuple(args.money) if args.money else None
    changes = SavegameHandler.apply_build(
        save,
        build,
        target_name=args.name,
        unequip_gear=not args.keep_gear,
        money=money,
        experience=args.xp,
        grant_abilities=not args.no_grant,
    )
    save.set_file_identity(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    save.write(out)

    a = save.avatar
    print(
        f"[+] {out}: {a.name} L{a.level}, XP {a.experience:,}, "
        f"{a.gold}g {a.silver}s {a.copper}c"
    )
    for r in changes.removed:
        print(
            f"    removed {proto.COMBAT_ABILITIES[r.item_id].name} "
            f"({r.item_id}) from {proto.CONTAINER_NAMES[r.container]}"
        )
    for r in changes.added:
        print(
            f"    added {proto.COMBAT_ABILITIES[r.item_id].name} "
            f"({r.item_id}) to spellbook slot {r.slot}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sfsave", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("dump", help="structural dump of saves")
    p.add_argument("saves", nargs="*")
    p.add_argument("--out", help="write <stem>.dump.txt/.payload.bin here")
    p.add_argument("--json", action="store_true", help="JSON instead of text")
    p.add_argument(
        "--hex", action="store_true", help="append a payload hex dump"
    )
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("diff", help="field and record diff of two saves")
    p.add_argument("a")
    p.add_argument("b")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("check", help="validate budgets, caps and abilities")
    p.add_argument("saves", nargs="*")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("roundtrip", help="verify parse -> serialize is exact")
    p.add_argument("saves", nargs="*")
    p.set_defaults(func=cmd_roundtrip)

    p = sub.add_parser(
        "inject", help="write a build/money into a template copy"
    )
    p.add_argument("template")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--build", help="build JSON (simulator export format)")
    p.add_argument("--name", help="in-game name (default: build name)")
    p.add_argument(
        "--money", nargs=3, type=int, metavar=("GOLD", "SILVER", "COPPER")
    )
    p.add_argument(
        "--level", type=int, help="character level (default: build level)"
    )
    p.add_argument(
        "--xp", type=int, help="experience; required if level changes"
    )
    p.add_argument("--keep-gear", action="store_true", help="do not unequip")
    p.add_argument(
        "--no-grant",
        action="store_true",
        help="do not add combat abilities the build's ranks grant",
    )
    p.add_argument("--force", action="store_true", help="inject invalid builds")
    p.add_argument("--overwrite", action="store_true", help="replace OUTPUT")
    p.set_defaults(func=cmd_inject)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, SavegameFormatError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
