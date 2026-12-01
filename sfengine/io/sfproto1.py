"""SpellForce 1 (Platinum Edition) character savegame format, protocol v1.

Single source of truth for the binary layout of ``save/char/*.sav`` files.
Every constant carries a confidence tag and the evidence behind it:

* CONFIRMED - holds in every sample save and/or was proven by a controlled
  save pair (one known in-game change between two saves).
* LIKELY    - consistent with all samples, but not proven by a controlled pair.
* UNKNOWN   - meaning not established; such regions are preserved verbatim.

Reference samples (``PATH_SFSAVES``): Nake (Lv1), Wild Fox (Lv9; AUTOSAVE,
Sold, Unequip), Shadow Priest (Lv3), Death Knight (Lv50). All little-endian.

File layout::

    0x00  36-byte uncompressed container header  (CONTAINER_HEADER)
    0x24  single zlib stream -> decompressed payload

Payload layout (offsets absolute within the decompressed payload)::

    0x0000        uint32 N1, UTF-16LE[N1]  save slot label ("Name~AUTOSAVE")
    4 + 2*N1      uint32 N2, UTF-16LE[N2]  absolute Windows path of the .sav
    P             avatar block (AVATAR_BLOCK), P = 8 + 2 * (N1 + N2)
    P + 231       RECORD_COUNT x 10-byte item records (ITEM_RECORD)

Avatar fields below are relative to P. The record list runs exactly to the
end of the payload in every sample (CONFIRMED, 7 saves).
"""

import struct

from typing import Final, NamedTuple

# ---------------------------------------------------------------------------
# Container header (file offsets 0x00..0x23)
# ---------------------------------------------------------------------------

# 6 x uint32 file header + chunk descriptor {u16 id, u32 csize, u16 type,
# u32 dsize}. CONFIRMED: sizes match disk / decompressed lengths in all saves.
CONTAINER_HEADER: Final = struct.Struct("<6IHIHI")
CONTAINER_HEADER_SIZE: Final[int] = CONTAINER_HEADER.size  # 36

MAGIC: Final[int] = 0xDD72DD12  # CONFIRMED: bytes 12 DD 72 DD in all saves
FORMAT_VERSION: Final[int] = 3  # CONFIRMED constant (all saves)
CHUNK_COUNT: Final[int] = 1  # CONFIRMED constant (all saves)
# 0x0C: game build. 0x9A (154 = v1.54) in all samples (CONFIRMED). 0xA1
# (v1.61, Steam) is reported by older notes - UNVERIFIED, no sample.
GAME_VERSIONS: Final[dict[int, str]] = {0x9A: "1.54", 0xA1: "1.61"}
# 0x14: 7001 in all saves, including ones the game wrote itself after an
# edit. CONFIRMED constant - it is NOT a checksum (nothing to recompute).
FILE_TYPE_ID: Final[int] = 7001
# 0x18: chunk id. Old notes report an engine assertion
# (UtlChunkedFile.cpp:771) when it is changed - never rewrite it.
CHUNK_ID: Final[int] = 1
CHUNK_TYPE: Final[int] = 8  # CONFIRMED constant (all saves)

# The game writes zlib streams with the default-level header (78 9C). No
# Python zlib level reproduces the game's compressed bytes exactly, so
# round-trip tests compare decompressed payloads, never compressed streams.
ZLIB_LEVEL: Final[int] = 6

# ---------------------------------------------------------------------------
# Payload prefix
# ---------------------------------------------------------------------------

PREFIX_COUNT: Final = struct.Struct("<I")  # UTF-16 code units, CONFIRMED
STRING_ENCODING: Final[str] = "utf-16le"

# ---------------------------------------------------------------------------
# Avatar block (relative to P)
# ---------------------------------------------------------------------------

# Field order of AVATAR_BLOCK, offsets relative to P:
#   +0    u32      timestamp     CONFIRMED: Unix UTC save time (Death Knight
#                                decodes to 18:41:12, its file mtime; Nake vs
#                                Wild Fox differ by the noted 11m07s)
#   +4    15s      unk_004       UNKNOWN, identical in all saves
#                                (00 00 01 00 00 00 00 00 00 00 00 64 00 00 00)
#   +19   u8       level         CONFIRMED (1/3/9/50)
#   +20   80s      name          CONFIRMED: UTF-16LE, NUL-terminated, zero-pad
#   +100  16s      unk_100       UNKNOWN uint16[8]; usually two equal halves
#                                (309,0,433,243) x2. Not affected by equipment
#   +116  7H       attributes    CONFIRMED, order = ATTRIBUTE_ORDER; budgets
#                                hold in all saves
#   +130  4H       resistances   LIKELY fire/ice/black/mind, 30 in all saves
#   +138  3H       speeds        LIKELY walk/fight/cast, 100 in all saves
#   +144  30s      abilities     CONFIRMED: 10 x (school, subtype, rank)
#   +174  u16      face_id       LIKELY: equals the face index seen in the
#                                character editor + 1 (21/19/16 vs 20/18/15)
#   +176  u32      copper        CONFIRMED by Wild Fox AUTOSAVE/Sold/Unequip
#   +180  u32      silver        CONFIRMED (same pair). Denominations are NOT
#   +184  u32      gold          CONFIRMED  normalised: 72841c / 1310s is valid
#   +188  8s       unk_188       UNKNOWN, zero in all saves
#   +196  u32      unk_196       UNKNOWN, 1 in all saves
#   +200  u32      experience    CONFIRMED (0 / 170 / 6561 / 3072913)
#   +204  u16      skill_free    CONFIRMED: unspent skill (ability) points.
#   +206  u16      stat_free     CONFIRMED: unspent attribute points. Death
#                                Knight L43 = 30/10, L50 = 44/45 (in-game);
#                                spent + free = level budget in both, 0/0 in
#                                every fully spent save
#   +208  17s      unk_208       UNKNOWN. +212 is u32 1 in all Wild Fox saves;
#                                +220 u32 is 0/40824/10411/3153/23974/75573
#                                and does NOT change with money (not money)
#   +225  u16      list_version  UNKNOWN meaning, 2 in all saves
#   +227  u32      record_count  CONFIRMED: records end exactly at EOF
AVATAR_BLOCK: Final = struct.Struct("<I15sB80s16s7H4H3H30sH3I8sIIHH17sHI")
AVATAR_BLOCK_SIZE: Final[int] = AVATAR_BLOCK.size  # 231

OFF_TIMESTAMP: Final[int] = 0
OFF_LEVEL: Final[int] = 19
OFF_NAME: Final[int] = 20
OFF_ATTRIBUTES: Final[int] = 116
OFF_ABILITIES: Final[int] = 144
OFF_COPPER: Final[int] = 176
OFF_EXPERIENCE: Final[int] = 200
OFF_SKILL_FREE: Final[int] = 204
OFF_STAT_FREE: Final[int] = 206
OFF_RECORD_COUNT: Final[int] = 227
OFF_RECORDS: Final[int] = AVATAR_BLOCK_SIZE

NAME_BUFFER_SIZE: Final[int] = 80
# 40 UTF-16 units fit the buffer; keep one for the terminating NUL.
NAME_MAX_CHARS: Final[int] = NAME_BUFFER_SIZE // 2 - 1

# Attribute storage order (alphabetical by English name). CONFIRMED: matches
# the in-game sheets of Nake, Wild Fox and Death Knight.
ATTRIBUTE_ORDER: Final[tuple[str, ...]] = (
    "Agility",
    "Charisma",
    "Dexterity",
    "Intelligence",
    "Stamina",
    "Strength",
    "Wisdom",
)

# ---------------------------------------------------------------------------
# Ability slots
# ---------------------------------------------------------------------------

ABILITY_SLOTS: Final[int] = 10
ABILITY_SLOT: Final = struct.Struct("<3B")  # school, subtype, rank
EMPTY_ABILITY: Final[tuple[int, int, int]] = (0xFF, 0xFF, 0xFF)
# Subtype 0 is the major school itself; 1..4 are its specializations
# (ids live in core.constants.SAVEGAME_SCHOOL_IDS / SAVEGAME_SUBTYPE_IDS).
SCHOOL_SUBTYPE: Final[int] = 0
# Slot order is the training order, NOT parent-then-children: Death Knight
# (written by the game) stores Shields (2,4) after Black Magic. Any order
# loads; the "parent must precede child" rule from older notes is refuted.

# ---------------------------------------------------------------------------
# Item records (10 bytes each, from P + 231 to EOF)
# ---------------------------------------------------------------------------

# container u8, tag u8, slot u16, item_id u16, quantity u16, pad u8, tag2 u8
# CONFIRMED layout (record count x 10 == remaining payload, all saves).
# tag/tag2 are constant within one save (Death Knight 0x31/0x77, Wild Fox
# 0x58/0x67, Nake 0/0) - UNKNOWN meaning; copied when records are moved.
ITEM_RECORD: Final = struct.Struct("<BBHHHBB")
ITEM_RECORD_SIZE: Final[int] = ITEM_RECORD.size  # 10

# Container ids.
CONTAINER_BACKPACK: Final[int] = 0x01  # CONFIRMED (Wild Fox Unequip):
#   slot = inventory cell, 0-based, row-major from the first page
CONTAINER_EQUIPMENT: Final[int] = 0x02  # CONFIRMED (Wild Fox Sold/Unequip)
CONTAINER_SPELLBOOK: Final[int] = 0x09  # LIKELY: spells + combat abilities
CONTAINER_CASTBAR: Final[int] = 0x0A  # LIKELY: slot = castbar position
CONTAINER_NAMES: Final[dict[int, str]] = {
    CONTAINER_BACKPACK: "Backpack",
    CONTAINER_EQUIPMENT: "Equipment",
    0x03: "Rune hero 1 equipment?",  # LIKELY: vanish when runes are sold
    0x04: "Rune hero 2 equipment?",
    0x05: "Rune hero 3 equipment?",
    0x06: "Rune hero 4 equipment?",
    0x07: "Rune hero 5 equipment?",
    CONTAINER_SPELLBOOK: "Spellbook",
    CONTAINER_CASTBAR: "Castbar",
    0x10: "Rune board?",  # UNKNOWN; 0x11..0x17 vanish when runes are sold
}
# Records are grouped by container. The game always places the backpack
# group first (CONFIRMED: every save that has one); other groups follow in
# an engine-specific order (09 10 11..26 02 03..07 0A).

# Equipment slots (container 0x02). CONFIRMED only for 1..3 via Wild Fox
# Sold/Unequip (Staff of Light, Spellweaver Robe, Hornbow). Death Knight
# also uses slots 0, 4, 5, 6 - meaning UNKNOWN.
EQUIPMENT_SLOT_NAMES: Final[dict[int, str]] = {
    1: "Right hand",
    2: "Body",
    3: "Left hand",
}


# Combat abilities granted by combat-art schools. They live in the spellbook
# (and, if the player drags them there, the castbar) like spells.
# CONFIRMED by the Nake L50 "melee-ranged" series: one rank-up per save, each
# adding exactly one id; names and ranks from the in-game messages.
# The game adds a new ability to the spellbook only (never the castbar), in
# the first free spellbook slot, and does NOT check the spellbook against
# skills on load (an injected character without HCA kept and could use its
# HCA abilities). Shift Life (7315) is one ability granted by LCA 14 OR
# HCA 14. Range Combat grants nothing at ranks 2, 14, 17 (6 -> 20 added none).
class CombatAbility(NamedTuple):
    name: str
    grants: tuple[tuple[str, int], ...]  # (school, minimum rank)


_LCA: Final[str] = "Light Combat Arts"
_HCA: Final[str] = "Heavy Combat Arts"
_RCA: Final[str] = "Range Combat Arts"

COMBAT_ABILITIES: Final[dict[int, CombatAbility]] = {
    3207: CombatAbility("War Cry", ((_HCA, 1),)),
    3208: CombatAbility("Benefactions", ((_HCA, 2),)),
    3209: CombatAbility("Patronize", ((_HCA, 4),)),
    3210: CombatAbility("Endurance", ((_HCA, 6),)),
    7314: CombatAbility("Riposte", ((_HCA, 17),)),
    3211: CombatAbility("Berserk", ((_LCA, 1),)),
    3212: CombatAbility("Blessing", ((_LCA, 2),)),
    3213: CombatAbility("Shelter", ((_LCA, 4),)),
    3214: CombatAbility("Durability", ((_LCA, 6),)),
    7316: CombatAbility("Critical Hits", ((_LCA, 17),)),
    7315: CombatAbility("Shift Life", ((_LCA, 14), (_HCA, 14))),
    3215: CombatAbility("Trueshot", ((_RCA, 1),)),
    3216: CombatAbility("Steelskin", ((_RCA, 4),)),
    3217: CombatAbility("Salvo", ((_RCA, 6),)),
}
