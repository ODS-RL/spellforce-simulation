"""Binary savegame reader, editor and build injector for SpellForce 1.

The layout itself (offsets, ids, confidence levels) lives in ``sfproto1``;
this module turns it into objects:

* ``Savegame`` parses a whole ``.sav`` file. Unknown regions are kept as raw
  bytes, so ``Savegame.from_bytes(raw).payload()`` reproduces the original
  decompressed payload byte for byte.
* ``SavegameHandler`` is the high-level API used by the GUI and the CLI:
  read a save into a ``CharacterBuild`` and inject a build (attributes,
  skills, level, money) into a copy of a template save.
"""

import ntpath
import os
import shutil
import zlib

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..core.constants import (
    BASE_ATTRIBUTE_VALUE,
    SAVEGAME_SCHOOL_IDS,
    SAVEGAME_SUBTYPE_IDS,
    SCHOOL_TREE,
)
from ..core.models import CharacterBuild
from ..core.rules import RulesEngine
from . import sfproto1 as proto


class SavegameFormatError(ValueError):
    """Raised when a file does not match the SpellForce 1 savegame format."""


# ---------------------------------------------------------------------------
# Low-level structures
# ---------------------------------------------------------------------------


@dataclass
class ContainerHeader:
    """The 36-byte uncompressed header in front of the zlib stream."""

    magic: int
    format_version: int
    chunk_count: int
    game_version: int
    reserved: int
    file_type: int
    chunk_id: int
    compressed_size: int
    chunk_type: int
    decompressed_size: int

    @classmethod
    def unpack(cls, raw: bytes) -> "ContainerHeader":
        if len(raw) < proto.CONTAINER_HEADER_SIZE:
            raise SavegameFormatError(
                "File is shorter than the 36-byte header."
            )
        header = cls(*proto.CONTAINER_HEADER.unpack_from(raw, 0))
        if header.magic != proto.MAGIC:
            raise SavegameFormatError(
                f"Invalid SpellForce 1 savegame signature: 0x{header.magic:08X}"
            )
        if header.chunk_count != proto.CHUNK_COUNT:
            raise SavegameFormatError(
                f"Unsupported chunk count {header.chunk_count} (expected 1)."
            )
        return header

    def pack(self) -> bytes:
        return proto.CONTAINER_HEADER.pack(
            self.magic,
            self.format_version,
            self.chunk_count,
            self.game_version,
            self.reserved,
            self.file_type,
            self.chunk_id,
            self.compressed_size,
            self.chunk_type,
            self.decompressed_size,
        )


@dataclass
class ItemRecord:
    """One 10-byte entry of the item/spell/rune list after the avatar."""

    container: int
    tag: int
    slot: int
    item_id: int
    quantity: int
    pad: int
    tag2: int

    @classmethod
    def unpack(cls, payload: bytes, offset: int) -> "ItemRecord":
        return cls(*proto.ITEM_RECORD.unpack_from(payload, offset))

    def pack(self) -> bytes:
        return proto.ITEM_RECORD.pack(
            self.container,
            self.tag,
            self.slot,
            self.item_id,
            self.quantity,
            self.pad,
            self.tag2,
        )


@dataclass
class Avatar:
    """The fixed-size avatar block at anchor P (see ``sfproto1``)."""

    timestamp: int
    unk_004: bytes
    level: int
    name_raw: bytes
    unk_100: bytes
    attributes: list[int]
    resistances: list[int]
    speeds: list[int]
    abilities: list[tuple[int, int, int]]
    face_id: int
    copper: int
    silver: int
    gold: int
    unk_188: bytes
    unk_196: int
    experience: int
    skill_points_free: int
    stat_points_free: int
    unk_208: bytes
    list_version: int

    @classmethod
    def unpack(cls, payload: bytes, offset: int) -> tuple["Avatar", int]:
        """Returns the avatar and the item record count that follows it."""
        f = proto.AVATAR_BLOCK.unpack_from(payload, offset)
        ability_bytes: bytes = f[19]
        abilities = [
            proto.ABILITY_SLOT.unpack_from(ability_bytes, i * 3)
            for i in range(proto.ABILITY_SLOTS)
        ]
        avatar = cls(
            timestamp=f[0],
            unk_004=f[1],
            level=f[2],
            name_raw=f[3],
            unk_100=f[4],
            attributes=list(f[5:12]),
            resistances=list(f[12:16]),
            speeds=list(f[16:19]),
            abilities=abilities,
            face_id=f[20],
            copper=f[21],
            silver=f[22],
            gold=f[23],
            unk_188=f[24],
            unk_196=f[25],
            experience=f[26],
            skill_points_free=f[27],
            stat_points_free=f[28],
            unk_208=f[29],
            list_version=f[30],
        )
        return avatar, f[31]

    def pack(self, record_count: int) -> bytes:
        if len(self.abilities) != proto.ABILITY_SLOTS:
            raise ValueError(
                f"Exactly {proto.ABILITY_SLOTS} ability slots are required."
            )
        ability_bytes = b"".join(
            proto.ABILITY_SLOT.pack(*slot) for slot in self.abilities
        )
        return proto.AVATAR_BLOCK.pack(
            self.timestamp,
            self.unk_004,
            self.level,
            self.name_raw,
            self.unk_100,
            *self.attributes,
            *self.resistances,
            *self.speeds,
            ability_bytes,
            self.face_id,
            self.copper,
            self.silver,
            self.gold,
            self.unk_188,
            self.unk_196,
            self.experience,
            self.skill_points_free,
            self.stat_points_free,
            self.unk_208,
            self.list_version,
            record_count,
        )

    @property
    def name(self) -> str:
        """In-game display name (NUL-terminated UTF-16LE buffer)."""
        text = self.name_raw.decode(proto.STRING_ENCODING, "surrogatepass")
        return text.split("\x00", 1)[0]

    @name.setter
    def name(self, value: str) -> None:
        if not value:
            raise ValueError("Avatar name must not be empty.")
        if len(value) > proto.NAME_MAX_CHARS:
            raise ValueError(
                f"Avatar name is limited to {proto.NAME_MAX_CHARS} characters."
            )
        encoded = value.encode(proto.STRING_ENCODING)
        self.name_raw = encoded.ljust(proto.NAME_BUFFER_SIZE, b"\x00")

    @property
    def saved_at(self) -> datetime:
        return datetime.fromtimestamp(self.timestamp, tz=timezone.utc)

    @property
    def trained_abilities(self) -> list[tuple[int, int, int]]:
        return [a for a in self.abilities if a != proto.EMPTY_ABILITY]


def _read_prefix_string(payload: bytes, offset: int) -> tuple[str, int]:
    """Reads a uint32-counted UTF-16LE string; returns (text, next offset)."""
    (count,) = proto.PREFIX_COUNT.unpack_from(payload, offset)
    start = offset + proto.PREFIX_COUNT.size
    end = start + 2 * count
    if end > len(payload):
        raise SavegameFormatError(f"String at 0x{offset:04X} overruns payload.")
    text = payload[start:end].decode(proto.STRING_ENCODING, "surrogatepass")
    return text, end


def _pack_prefix_string(text: str) -> bytes:
    encoded = text.encode(proto.STRING_ENCODING, "surrogatepass")
    return proto.PREFIX_COUNT.pack(len(encoded) // 2) + encoded


@dataclass
class Savegame:
    """A fully parsed SpellForce 1 character savegame."""

    header: ContainerHeader
    slot_label: str
    save_path: str
    avatar: Avatar
    records: list[ItemRecord] = field(default_factory=list)

    # --- Parsing / serialization -------------------------------------------

    @classmethod
    def from_bytes(cls, raw: bytes) -> "Savegame":
        header = ContainerHeader.unpack(raw)
        compressed = raw[proto.CONTAINER_HEADER_SIZE :]
        if header.compressed_size != len(compressed):
            raise SavegameFormatError(
                f"Header says {header.compressed_size} compressed bytes, "
                f"file has {len(compressed)}."
            )
        try:
            payload = zlib.decompress(compressed)
        except zlib.error as e:
            raise SavegameFormatError(f"Decompression failed: {e}") from e
        if header.decompressed_size != len(payload):
            raise SavegameFormatError(
                f"Header says {header.decompressed_size} decompressed bytes, "
                f"payload has {len(payload)}."
            )
        return cls.from_payload(header, payload)

    @classmethod
    def from_payload(
        cls, header: ContainerHeader, payload: bytes
    ) -> "Savegame":
        slot_label, offset = _read_prefix_string(payload, 0)
        save_path, anchor = _read_prefix_string(payload, offset)
        if anchor + proto.AVATAR_BLOCK_SIZE > len(payload):
            raise SavegameFormatError("Payload ends inside the avatar block.")
        avatar, count = Avatar.unpack(payload, anchor)
        records_start = anchor + proto.OFF_RECORDS
        records_end = records_start + count * proto.ITEM_RECORD_SIZE
        if records_end != len(payload):
            raise SavegameFormatError(
                f"{count} records end at 0x{records_end:04X}, "
                f"payload ends at 0x{len(payload):04X}."
            )
        records = [
            ItemRecord.unpack(
                payload, records_start + i * proto.ITEM_RECORD_SIZE
            )
            for i in range(count)
        ]
        return cls(header, slot_label, save_path, avatar, records)

    @classmethod
    def from_file(cls, filepath: str | os.PathLike[str]) -> "Savegame":
        path = Path(filepath)
        if not path.exists():
            raise FileNotFoundError(f"Savegame not found: {path}")
        return cls.from_bytes(path.read_bytes())

    def payload(self) -> bytes:
        """Serializes the decompressed payload."""
        return b"".join(
            (
                _pack_prefix_string(self.slot_label),
                _pack_prefix_string(self.save_path),
                self.avatar.pack(len(self.records)),
                *(r.pack() for r in self.records),
            )
        )

    def to_bytes(self) -> bytes:
        """Serializes the full file; header sizes are recomputed."""
        payload = self.payload()
        compressed = zlib.compress(payload, proto.ZLIB_LEVEL)
        self.header.compressed_size = len(compressed)
        self.header.decompressed_size = len(payload)
        return self.header.pack() + compressed

    def write(self, filepath: str | os.PathLike[str]) -> None:
        Path(filepath).write_bytes(self.to_bytes())

    # --- Derived values ------------------------------------------------------

    @property
    def anchor(self) -> int:
        """Absolute payload offset P of the avatar block."""
        return 8 + 2 * (len(self.slot_label) + len(self.save_path))

    @property
    def records_offset(self) -> int:
        return self.anchor + proto.OFF_RECORDS

    def records_in(self, container: int) -> list[ItemRecord]:
        return [r for r in self.records if r.container == container]

    # --- Edits ---------------------------------------------------------------

    def set_file_identity(self, filepath: str | os.PathLike[str]) -> None:
        """Points the embedded slot label and path at a new file name.

        The game stores ``<file stem>`` as the slot label and the absolute
        Windows path of the file; both are length-prefixed, so P shifts.
        """
        filename = Path(filepath).name
        self.slot_label = Path(filename).stem
        directory = ntpath.dirname(self.save_path)
        self.save_path = (
            ntpath.join(directory, filename) if directory else filename
        )

    def unequip_all(self) -> int:
        """Moves equipped items into the backpack, like the game does.

        Equipped records become backpack records in the first free cells,
        in equipment order; the backpack group stays first in the list.
        Reproduces Wild Fox ``Sold`` -> ``Unequip`` byte for byte.
        Returns the number of moved items.
        """
        equipped = self.records_in(proto.CONTAINER_EQUIPMENT)
        if not equipped:
            return 0
        backpack = self.records_in(proto.CONTAINER_BACKPACK)
        used = {r.slot for r in backpack}
        free_cells = (cell for cell in range(0x10000) if cell not in used)
        for record in equipped:
            record.container = proto.CONTAINER_BACKPACK
            record.slot = next(free_cells)
        backpack.extend(equipped)
        others = [
            r
            for r in self.records
            if r.container
            not in (proto.CONTAINER_BACKPACK, proto.CONTAINER_EQUIPMENT)
        ]
        self.records = backpack + others
        return len(equipped)

    def add_to_spellbook(self, item_id: int) -> ItemRecord:
        """Adds an item to the first free spellbook slot, like the game.

        The spellbook group follows the backpack group (or leads the list);
        tag bytes are copied from the save's existing records. Matches the
        game's own LCA/HCA rank-up saves (Nake "melee-ranged" series).
        """
        book = self.records_in(proto.CONTAINER_SPELLBOOK)
        used = {r.slot for r in book}
        slot = next(s for s in range(0x10000) if s not in used)
        tag, tag2 = (
            (self.records[0].tag, self.records[0].tag2)
            if self.records
            else (0, 0)
        )
        record = ItemRecord(
            proto.CONTAINER_SPELLBOOK, tag, slot, item_id, 1, 0, tag2
        )
        if book:
            last = book[-1]
            index = next(i for i, r in enumerate(self.records) if r is last) + 1
        else:
            index = len(self.records_in(proto.CONTAINER_BACKPACK))
        self.records.insert(index, record)
        return record

    def remove_items(
        self, containers: set[int], item_ids: set[int]
    ) -> list[ItemRecord]:
        """Removes records of the given ids from the given containers."""
        removed = [
            r
            for r in self.records
            if r.container in containers and r.item_id in item_ids
        ]
        removed_ids = {id(r) for r in removed}
        self.records = [r for r in self.records if id(r) not in removed_ids]
        return removed


# ---------------------------------------------------------------------------
# Domain mapping (CharacterBuild <-> ability slots)
# ---------------------------------------------------------------------------

_SCHOOL_BY_ID: dict[int, str] = {v: k for k, v in SAVEGAME_SCHOOL_IDS.items()}


def ability_name(school_id: int, subtype: int) -> str | None:
    """Maps an ability slot to its school or specialization name."""
    school = _SCHOOL_BY_ID.get(school_id)
    if school is None:
        return None
    if subtype == proto.SCHOOL_SUBTYPE:
        return school
    for spec in SCHOOL_TREE[school]:
        if SAVEGAME_SUBTYPE_IDS.get(spec) == subtype:
            return spec
    return None


def build_from_avatar(avatar: Avatar) -> CharacterBuild:
    """Converts a parsed avatar into a simulator ``CharacterBuild``."""
    stats = dict(zip(proto.ATTRIBUTE_ORDER, avatar.attributes))
    build = CharacterBuild(name=avatar.name or "Avatar", level=avatar.level)
    build.invested_attributes = {
        attr: max(0, value - BASE_ATTRIBUTE_VALUE)
        for attr, value in stats.items()
    }
    for school_id, subtype, rank in avatar.trained_abilities:
        name = ability_name(school_id, subtype)
        if name in build.schools:
            build.schools[name] = rank
        elif name in build.specializations:
            build.specializations[name] = rank
    return build


def encode_abilities(
    build: CharacterBuild,
    current: list[tuple[int, int, int]] | None = None,
) -> list[tuple[int, int, int]]:
    """Encodes trained schools/specializations into the 10 ability slots.

    Abilities already present in ``current`` keep their slot order (only
    the rank changes), so re-injecting an unchanged build is a no-op. New
    abilities follow, each school before its specializations; the game
    accepts any order (see ``sfproto1``).
    """
    wanted: dict[tuple[int, int], int] = {}
    for school, rank in build.schools.items():
        if rank <= 0:
            continue
        school_id = SAVEGAME_SCHOOL_IDS[school]
        wanted[(school_id, proto.SCHOOL_SUBTYPE)] = rank
        for spec in SCHOOL_TREE.get(school, []):
            spec_rank = build.specializations.get(spec, 0)
            if spec_rank > 0:
                wanted[(school_id, SAVEGAME_SUBTYPE_IDS[spec])] = spec_rank
    kept = [(t, s) for t, s, _ in (current or []) if (t, s) in wanted]
    order = kept + [key for key in wanted if key not in kept]
    slots = [(t, s, wanted[(t, s)]) for t, s in order]
    orphan_specs = [
        spec
        for school, specs in SCHOOL_TREE.items()
        if build.schools.get(school, 0) <= 0
        for spec in specs
        if build.specializations.get(spec, 0) > 0
    ]
    if orphan_specs:
        raise ValueError(
            "Specializations without a trained school: "
            + ", ".join(orphan_specs)
        )
    if len(slots) > proto.ABILITY_SLOTS:
        raise ValueError(
            f"Build needs {len(slots)} ability slots; the save has "
            f"{proto.ABILITY_SLOTS}."
        )
    return slots + [proto.EMPTY_ABILITY] * (proto.ABILITY_SLOTS - len(slots))


def granted_combat_abilities(build: CharacterBuild) -> list[int]:
    """Combat ability ids the build's school ranks grant.

    Ordered like the game grants them while training: by the lowest rank
    that unlocks each ability, then by id.
    """
    granted: list[tuple[int, int]] = []
    for item_id, ability in proto.COMBAT_ABILITIES.items():
        unlocked = [
            rank
            for school, rank in ability.grants
            if build.schools.get(school, 0) >= rank
        ]
        if unlocked:
            granted.append((min(unlocked), item_id))
    return [item_id for _, item_id in sorted(granted)]


def orphaned_combat_abilities(
    save: Savegame, build: CharacterBuild
) -> list[ItemRecord]:
    """Spellbook/castbar combat abilities the build's ranks do not grant."""
    granted = set(granted_combat_abilities(build))
    containers = (proto.CONTAINER_SPELLBOOK, proto.CONTAINER_CASTBAR)
    return [
        r
        for r in save.records
        if r.container in containers
        and r.item_id in proto.COMBAT_ABILITIES
        and r.item_id not in granted
    ]


def missing_combat_abilities(
    save: Savegame, build: CharacterBuild
) -> list[int]:
    """Granted combat abilities absent from the spellbook, in grant order."""
    present = {r.item_id for r in save.records_in(proto.CONTAINER_SPELLBOOK)}
    return [i for i in granted_combat_abilities(build) if i not in present]


@dataclass
class AbilityChanges:
    """Combat-ability records changed by ``SavegameHandler.apply_build``."""

    removed: list[ItemRecord] = field(default_factory=list)
    added: list[ItemRecord] = field(default_factory=list)


# ---------------------------------------------------------------------------
# High-level API (GUI / CLI)
# ---------------------------------------------------------------------------


@dataclass
class SavegameMetadata:
    """Contains raw state information extracted from a .sav file."""

    filepath: str
    profile_name: str
    install_path: str
    level: int
    experience: int
    stats: dict[str, int] = field(default_factory=dict)
    abilities: list[tuple[str, int]] = field(default_factory=list)
    equipped_items: list[tuple[int, str, int]] = field(default_factory=list)
    money: tuple[int, int, int] = (0, 0, 0)  # gold, silver, copper
    payload_size: int = 0
    saved_at: datetime | None = None


class SavegameHandler:
    """Authoritative parser and serializer for SpellForce 1 character saves."""

    @classmethod
    def read_savegame(
        cls, filepath: str
    ) -> tuple[CharacterBuild, SavegameMetadata]:
        """Reads a .sav file into a build plus display metadata."""
        save = Savegame.from_file(filepath)
        avatar = save.avatar
        abilities = [
            (ability_name(t, s) or f"Unknown ({t}, {s})", rank)
            for t, s, rank in avatar.trained_abilities
        ]
        equipped = [
            (
                r.slot,
                proto.EQUIPMENT_SLOT_NAMES.get(r.slot, f"Slot {r.slot}"),
                r.item_id,
            )
            for r in save.records_in(proto.CONTAINER_EQUIPMENT)
        ]
        metadata = SavegameMetadata(
            filepath=filepath,
            profile_name=avatar.name,
            install_path=save.save_path,
            level=avatar.level,
            experience=avatar.experience,
            stats=dict(zip(proto.ATTRIBUTE_ORDER, avatar.attributes)),
            abilities=abilities,
            equipped_items=equipped,
            money=(avatar.gold, avatar.silver, avatar.copper),
            payload_size=len(save.payload()),
            saved_at=avatar.saved_at,
        )
        return build_from_avatar(avatar), metadata

    @classmethod
    def apply_build(
        cls,
        save: Savegame,
        build: CharacterBuild,
        target_name: str | None = None,
        unequip_gear: bool = True,
        money: tuple[int, int, int] | None = None,
        experience: int | None = None,
        grant_abilities: bool = True,
    ) -> AbilityChanges:
        """Writes a build into a parsed save in memory.

        ``money`` is (gold, silver, copper). ``experience`` is required when
        the level changes: the XP table is not decoded yet, and a level the
        XP does not reach is the prime suspect for "Player data is invalid".
        Unspent attribute/skill points are set to the level budget minus the
        build's spending (as the game stores them), so an under-spent build
        leaves points to distribute in-game.
        Combat abilities follow the combat-art ranks: abilities the ranks no
        longer grant are removed from spellbook and castbar; with
        ``grant_abilities`` the missing ones are added to the spellbook, as
        the game does on rank-up (the castbar is left to the player).
        Returns the removed and added combat-ability records.
        """
        avatar = save.avatar
        level = max(1, min(50, build.level))
        if experience is None and level != avatar.level:
            raise ValueError(
                f"Level changes from {avatar.level} to {level}: pass the "
                "experience for the new level (e.g. taken from a real save "
                "at that level), or use a template save at that level."
            )

        avatar.name = (target_name or build.name).strip() or "Avatar"
        avatar.level = level
        avatar.attributes = [
            BASE_ATTRIBUTE_VALUE + build.invested_attributes.get(attr, 0)
            for attr in proto.ATTRIBUTE_ORDER
        ]
        avatar.abilities = encode_abilities(build, avatar.abilities)
        # Free points = level budget - spent; over-budget builds get 0 here
        # (RulesEngine.validate_build reports them before injection).
        stats_spent = sum(build.invested_attributes.values())
        skills_spent = sum(build.schools.values()) + sum(
            build.specializations.values()
        )
        avatar.stat_points_free = max(
            0, RulesEngine.get_stat_points_budget(level) - stats_spent
        )
        avatar.skill_points_free = max(
            0, RulesEngine.get_skill_points_budget(level) - skills_spent
        )
        if experience is not None:
            avatar.experience = experience
        if money is not None:
            avatar.gold, avatar.silver, avatar.copper = money

        changes = AbilityChanges()
        orphans = orphaned_combat_abilities(save, build)
        changes.removed = save.remove_items(
            {proto.CONTAINER_SPELLBOOK, proto.CONTAINER_CASTBAR},
            {r.item_id for r in orphans},
        )
        if grant_abilities:
            changes.added = [
                save.add_to_spellbook(item_id)
                for item_id in missing_combat_abilities(save, build)
            ]
        if unequip_gear:
            save.unequip_all()
        return changes

    @classmethod
    def inject_build(
        cls,
        source_sav_path: str,
        build: CharacterBuild,
        target_name: str | None = None,
        unequip_gear: bool = True,
        output_sav_path: str | None = None,
        money: tuple[int, int, int] | None = None,
        experience: int | None = None,
    ) -> str:
        """Injects a CharacterBuild into a copy of a template save.

        The output defaults to ``<name>~AUTOSAVE.sav`` next to the source;
        an existing output file is backed up to ``.bak`` first.
        """
        save = Savegame.from_file(source_sav_path)
        cls.apply_build(
            save,
            build,
            target_name=target_name,
            unequip_gear=unequip_gear,
            money=money,
            experience=experience,
        )

        if output_sav_path:
            out_file = output_sav_path
        else:
            out_filename = f"{save.avatar.name}~AUTOSAVE.sav"
            out_file = os.path.join(
                os.path.dirname(source_sav_path), out_filename
            )

        save.set_file_identity(out_file)
        if os.path.exists(out_file):
            shutil.copy2(out_file, out_file + ".bak")
        save.write(out_file)
        return out_file
