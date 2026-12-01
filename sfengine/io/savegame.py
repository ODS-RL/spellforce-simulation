"""Binary savegame reader, re-packer, and build injector for SpellForce 1."""

import os
import shutil
import struct
import zlib

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from ..core.constants import (
    BASE_ATTRIBUTE_VALUE,
    SAVEGAME_SCHOOL_IDS,
    SAVEGAME_STAT_ORDER,
    SAVEGAME_SUBTYPE_IDS,
    SCHOOL_TREE,
)
from ..core.models import CharacterBuild


EQUIPMENT_SLOT_NAMES: Tuple[str, ...] = (
    "Helmet / Head",
    "Chest Armor",
    "Legs / Greaves",
    "Right Hand (Weapon 1)",
    "Left Hand (Shield / Weapon 2)",
    "Left Ring",
    "Right Ring",
    "Ranged Weapon",
)

# Fixed in-engine byte offsets within the 5,239-byte decompressed payload
OFFSET_LEVEL = 0x00D9
OFFSET_AVATAR_NAME = 0x00DA
OFFSET_STATS = 0x013A
OFFSET_ABILITIES = 0x0156
OFFSET_EXPERIENCE = 0x018F
OFFSET_EQUIPMENT = 0x01AE


@dataclass
class SavegameMetadata:
    """Contains raw state information extracted from a .sav file."""

    filepath: str
    profile_name: str
    install_path: str
    level: int
    experience: int
    stats: Dict[str, int] = field(default_factory=dict)
    abilities: List[Tuple[str, int]] = field(default_factory=list)
    equipped_items: List[Tuple[int, str, int]] = field(default_factory=list)


class SavegameHandler:
    """Authoritative in-place parser and serializer for SpellForce 1 character saves."""

    @classmethod
    def read_savegame(
        cls, filepath: str
    ) -> Tuple[CharacterBuild, SavegameMetadata]:
        """Reads a .sav file using fixed-offset decoding."""
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Savegame not found: {filepath}")

        with open(filepath, "rb") as f:
            raw = f.read()

        if len(raw) < 36 or raw[:4] != b"\x12\xdd\x72\xdd":
            raise ValueError("Invalid SpellForce 1 savegame signature.")

        payload = zlib.decompress(raw[36:])

        # 1. Read Avatar Name from fixed buffer at 0x00DA
        name_raw = payload[OFFSET_AVATAR_NAME : OFFSET_AVATAR_NAME + 64]
        # Null-terminated UTF-16LE string
        null_pos = 0
        for i in range(0, len(name_raw) - 1, 2):
            if name_raw[i] == 0 and name_raw[i + 1] == 0:
                null_pos = i
                break
        name = (
            name_raw[:null_pos].decode("utf-16le", errors="ignore")
            if null_pos > 0
            else "Avatar"
        )

        # 2. Extract Character Level & Experience
        level = payload[OFFSET_LEVEL] if len(payload) > OFFSET_LEVEL else 50
        xp = struct.unpack_from("<I", payload, OFFSET_EXPERIENCE)[0]

        # 3. Extract the 7 Primary Attributes from fixed offset 0x013A
        stats_raw = struct.unpack_from("<7H", payload, OFFSET_STATS)
        stats_dict = {
            stat_name: val
            for stat_name, val in zip(SAVEGAME_STAT_ORDER, stats_raw)
        }

        # 4. Extract 10 Ability Slots (3 bytes each) from fixed offset 0x0156
        id_to_school = {v: k for k, v in SAVEGAME_SCHOOL_IDS.items()}
        schools_dict = {s: 0 for s in SCHOOL_TREE}
        specs_dict = {
            spec: 0 for specs in SCHOOL_TREE.values() for spec in specs
        }
        abilities_list = []

        for i in range(10):
            slot_off = OFFSET_ABILITIES + (i * 3)
            s_type, s_sub, s_rank = payload[slot_off : slot_off + 3]
            if s_type != 0xFF:
                school_name = id_to_school.get(s_type)
                if school_name:
                    if s_sub == 0:
                        schools_dict[school_name] = s_rank
                        abilities_list.append((school_name, s_rank))
                    else:
                        spec_name = None
                        for sp, sub_id in SAVEGAME_SUBTYPE_IDS.items():
                            if (
                                sub_id == s_sub
                                and sp in SCHOOL_TREE[school_name]
                            ):
                                spec_name = sp
                                break
                        if spec_name:
                            specs_dict[spec_name] = s_rank
                            abilities_list.append((spec_name, s_rank))

        # 5. Extract Equipped Items (Slots 0..7) from fixed offset 0x01AE
        equipped = []
        for slot_idx in range(8):
            item_rec_off = OFFSET_EQUIPMENT + (slot_idx * 10)
            item_id = struct.unpack_from("<H", payload, item_rec_off + 3)[0]
            slot_label = (
                EQUIPMENT_SLOT_NAMES[slot_idx]
                if slot_idx < len(EQUIPMENT_SLOT_NAMES)
                else f"Slot {slot_idx}"
            )
            equipped.append((slot_idx, slot_label, item_id))

        build = CharacterBuild(
            name=name,
            level=level,
            invested_attributes={
                attr: max(
                    0,
                    stats_dict.get(attr, BASE_ATTRIBUTE_VALUE)
                    - BASE_ATTRIBUTE_VALUE,
                )
                for attr in stats_dict
            },
            schools=schools_dict,
            specializations=specs_dict,
        )

        metadata = SavegameMetadata(
            filepath=filepath,
            profile_name=name,
            install_path=filepath,
            level=level,
            experience=xp,
            stats=stats_dict,
            abilities=abilities_list,
            equipped_items=equipped,
        )

        return build, metadata

    @classmethod
    def inject_build(
        cls,
        source_sav_path: str,
        build: CharacterBuild,
        target_name: Optional[str] = None,
        unequip_gear: bool = True,
        output_sav_path: Optional[str] = None,
    ) -> str:
        """Injects a CharacterBuild in-place, preserving fixed 5,239-byte alignment."""
        with open(source_sav_path, "rb") as f:
            raw = f.read()

        payload = bytearray(zlib.decompress(raw[36:]))
        expected_len = len(payload)

        profile_name = (
            target_name.strip() if target_name else build.name.strip()
        ) or "Avatar"

        # 1. Overwrite Save Slot Name at 0x0004 (Keep exact 21 UTF-16 chars = 42 bytes without clipping ~AUTOSAVE)
        clean_name = profile_name[:12]
        slot_label = f"{clean_name}~AUTOSAVE".ljust(21)
        slot_label_utf16 = slot_label.encode("utf-16le")[:42]
        payload[0x0004 : 0x0004 + 42] = slot_label_utf16

        # 2. Overwrite In-Game Avatar Display Name at 0x00DA (78-byte zero-padded buffer)
        name_utf16 = profile_name.encode("utf-16le")[:64]
        payload[OFFSET_AVATAR_NAME : OFFSET_AVATAR_NAME + 78] = b"\x00" * 78
        payload[OFFSET_AVATAR_NAME : OFFSET_AVATAR_NAME + len(name_utf16)] = (
            name_utf16
        )

        # 3. Overwrite Level at 0x00D9
        payload[OFFSET_LEVEL] = max(1, min(50, build.level))

        # 4. Overwrite the 7 Stats at 0x013A (Strict Alphabetical Sequence)
        for idx, stat_name in enumerate(SAVEGAME_STAT_ORDER):
            stat_val = BASE_ATTRIBUTE_VALUE + build.invested_attributes.get(
                stat_name, 0
            )
            struct.pack_into("<H", payload, OFFSET_STATS + (idx * 2), stat_val)

        # 5. Overwrite Abilities at 0x0156 (Parent immediately followed by its children)
        ability_tuples = []
        for school, rank in build.schools.items():
            if rank > 0:
                s_id = SAVEGAME_SCHOOL_IDS.get(school, 0)
                # Append parent school
                ability_tuples.append((s_id, 0, rank))
                # Group child specializations directly after their parent school
                for spec in SCHOOL_TREE.get(school, []):
                    spec_rank = build.specializations.get(spec, 0)
                    if spec_rank > 0:
                        sub_id = SAVEGAME_SUBTYPE_IDS.get(spec, 0)
                        ability_tuples.append((s_id, sub_id, spec_rank))

        for slot_idx in range(10):
            slot_off = OFFSET_ABILITIES + (slot_idx * 3)
            if slot_idx < len(ability_tuples):
                t, s, r = ability_tuples[slot_idx]
                payload[slot_off : slot_off + 3] = bytes([t, s, r])
            else:
                payload[slot_off : slot_off + 3] = b"\xff\xff\xff"

        # 6. Scrub Orphaned Combat Spells (IDs 3207..3215) if Combat Arts are no longer trained
        has_heavy_combat = build.schools.get("Heavy Combat Arts", 0) > 0
        has_light_combat = build.schools.get("Light Combat Arts", 0) > 0
        has_range_combat = build.schools.get("Range Combat Arts", 0) > 0

        combat_spells_to_clear = set()
        if not has_heavy_combat:
            combat_spells_to_clear.update(
                [3207, 3208, 3209, 3210]
            )  # Warcry, Benefactions, Patronize, Endurance
        if not has_light_combat:
            combat_spells_to_clear.update(
                [3211, 3212, 3213, 3214]
            )  # Berserk, Blessing, Shelter, Durability
        if not has_range_combat:
            combat_spells_to_clear.update([3215, 3216])  # Trueshot, Salvo

        if combat_spells_to_clear:
            for spell_id in combat_spells_to_clear:
                pat = struct.pack("<H", spell_id)
                # Search after abilities array up to end of payload
                pos = OFFSET_ABILITIES + 30
                while True:
                    pos = payload.find(pat, pos)
                    if pos == -1:
                        break
                    # Zero out the orphaned spell reference
                    payload[pos : pos + 2] = b"\x00\x00"
                    pos += 2

        # 7. Overwrite Experience at 0x018F (3,070,000 XP for Level 50)
        target_xp = 3070000 if build.level >= 50 else 455000
        struct.pack_into("<I", payload, OFFSET_EXPERIENCE, target_xp)

        # 8. Safe Unequip Routine (Zero out Avatar Slots 0..7 at 0x01AE)
        if unequip_gear:
            for slot_idx in range(8):
                item_rec_off = OFFSET_EQUIPMENT + (slot_idx * 10)
                struct.pack_into("<HHH", payload, item_rec_off + 3, 0, 0, 0)

        # Enforce invariant: payload must not drift by even 1 byte
        assert len(payload) == expected_len, (
            f"Payload size drifted: {len(payload)} != {expected_len}"
        )

        # 8. Recompress with zlib level 9
        compressed = zlib.compress(bytes(payload), level=9)

        # 9. Update Container Header (PRESERVE Chunk ID at 0x18 and Flags at 0x1E)
        header = bytearray(raw[:36])
        struct.pack_into(
            "<I", header, 0x1A, len(compressed)
        )  # 4-byte compressed size
        struct.pack_into(
            "<I", header, 0x20, len(payload)
        )  # 4-byte uncompressed size (5,239)

        # 10. Determine Output File Path
        if output_sav_path:
            out_file = output_sav_path
        else:
            out_filename = f"{profile_name}~AUTOSAVE.sav"
            out_file = os.path.join(
                os.path.dirname(source_sav_path), out_filename
            )

        if os.path.exists(out_file):
            shutil.copy2(out_file, out_file + ".bak")

        with open(out_file, "wb") as f:
            f.write(header + compressed)

        return out_file
