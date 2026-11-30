"""Binary savegame reader, re-packer, and build injector for SpellForce 1."""

import os
import shutil
import struct
import zlib

from dataclasses import dataclass, field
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


@dataclass
class SavegameMetadata:
    """Contains raw state information extracted from a .sav file."""

    filepath: str
    profile_name: str
    install_path: str
    level: int
    experience: int
    anchor_p: int
    stats: Dict[str, int] = field(default_factory=dict)
    abilities: List[Tuple[str, int]] = field(default_factory=list)
    equipped_items: List[Tuple[int, str, int]] = field(default_factory=list)


class SavegameHandler:
    """Authoritative parser and serializer for SpellForce 1 character saves."""

    @classmethod
    def read_savegame(
        cls, filepath: str
    ) -> Tuple[CharacterBuild, SavegameMetadata]:
        """Reads a .sav file and reconstructs a CharacterBuild and SavegameMetadata."""
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Savegame not found: {filepath}")

        with open(filepath, "rb") as f:
            raw = f.read()

        if len(raw) < 36 or raw[:4] != b"\x12\xdd\x72\xdd":
            raise ValueError("Invalid SpellForce 1 savegame signature.")

        payload = zlib.decompress(raw[36:])

        # 1. Parse Name & Path Pascal UTF-16LE Strings
        name_len = struct.unpack_from("<I", payload, 0x0000)[0]
        name = payload[4 : 4 + (name_len * 2)].decode(
            "utf-16le", errors="ignore"
        )

        path_len_offset = 4 + (name_len * 2)
        path_len = struct.unpack_from("<I", payload, path_len_offset)[0]
        path_str_offset = path_len_offset + 4
        install_path = payload[
            path_str_offset : path_str_offset + (path_len * 2)
        ].decode("utf-16le", errors="ignore")

        # Dynamic Anchor Pointer P
        P = path_str_offset + (path_len * 2)

        # 2. Extract Character Level & Stats
        level = payload[P + 19] if len(payload) > P + 19 else 1
        stats_raw = struct.unpack_from("<7H", payload, P + 116)
        stats_dict = {
            stat_name: val
            for stat_name, val in zip(SAVEGAME_STAT_ORDER, stats_raw)
        }

        # 3. Extract 10 Ability Slots (3 bytes each: Type, Subtype, Rank)
        id_to_school = {v: k for k, v in SAVEGAME_SCHOOL_IDS.items()}
        id_to_subtype = {v: k for k, v in SAVEGAME_SUBTYPE_IDS.items()}

        schools_dict = {s: 0 for s in SCHOOL_TREE}
        specs_dict = {
            spec: 0 for specs in SCHOOL_TREE.values() for spec in specs
        }
        abilities_list = []

        for i in range(10):
            slot_off = P + 144 + (i * 3)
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

        # 4. Extract Experience & Equipped Items (Slots 0..7)
        xp = struct.unpack_from("<I", payload, P + 201)[0]
        equipped = []
        for slot_idx in range(8):
            item_rec_off = P + 232 + (slot_idx * 10)
            item_id = struct.unpack_from("<H", payload, item_rec_off + 3)[0]
            slot_label = (
                EQUIPMENT_SLOT_NAMES[slot_idx]
                if slot_idx < len(EQUIPMENT_SLOT_NAMES)
                else f"Slot {slot_idx}"
            )
            equipped.append((slot_idx, slot_label, item_id))

        # Build CharacterBuild domain model
        clean_name = name.split("~")[0] if "~" in name else name
        build = CharacterBuild(
            name=clean_name,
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
            install_path=install_path,
            level=level,
            experience=xp,
            anchor_p=P,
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
        """Injects a CharacterBuild into a savegame with dynamic path re-alignment and backup."""
        with open(source_sav_path, "rb") as f:
            raw = f.read()

        payload = bytearray(zlib.decompress(raw[36:]))

        # 1. Parse Old Name & Path Lengths
        old_name_len = struct.unpack_from("<I", payload, 0)[0]
        old_path_len_off = 4 + (old_name_len * 2)
        old_path_len = struct.unpack_from("<I", payload, old_path_len_off)[0]
        old_path_bytes_off = old_path_len_off + 4
        old_path = payload[
            old_path_bytes_off : old_path_bytes_off + (old_path_len * 2)
        ].decode("utf-16le")
        P_old = old_path_bytes_off + (old_path_len * 2)

        # 2. Resolve New Name and File Path
        profile_name = (
            target_name.strip() if target_name else build.name.strip()
        )
        save_internal_name = f"{profile_name}~AUTOSAVE"

        if output_sav_path:
            out_file = output_sav_path
            new_path = os.path.abspath(out_file)
        else:
            old_dir = (
                os.path.dirname(old_path)
                if old_path
                else os.path.dirname(source_sav_path)
            )
            out_filename = f"{profile_name}~AUTOSAVE.sav"
            out_file = os.path.join(
                os.path.dirname(source_sav_path), out_filename
            )
            new_path = os.path.join(old_dir, out_filename)

        # 3. Construct Variable Length Prefix
        new_name_utf16 = save_internal_name.encode("utf-16le")
        new_path_utf16 = new_path.encode("utf-16le")

        prefix = (
            struct.pack("<I", len(save_internal_name))
            + new_name_utf16
            + struct.pack("<I", len(new_path))
            + new_path_utf16
        )
        P_new = len(prefix)

        # 4. Reconstruct Payload (Prefix + Payload from old anchor)
        new_payload = bytearray(prefix + payload[P_old:])

        # 5. Overwrite Character Level & XP
        new_payload[P_new + 19] = max(1, min(50, build.level))

        # 6. Overwrite the 7 Stats (Alphabetical Sequence)
        stat_base_off = P_new + 116
        for idx, stat_name in enumerate(SAVEGAME_STAT_ORDER):
            stat_val = BASE_ATTRIBUTE_VALUE + build.invested_attributes.get(
                stat_name, 0
            )
            struct.pack_into(
                "<H", new_payload, stat_base_off + (idx * 2), stat_val
            )

        # 7. Overwrite Abilities (10 Slots of 3 Bytes)
        ability_tuples = []
        for school, rank in build.schools.items():
            if rank > 0:
                s_id = SAVEGAME_SCHOOL_IDS.get(school, 0)
                ability_tuples.append((s_id, 0, rank))

        for spec, rank in build.specializations.items():
            if rank > 0:
                parent = None
                for sch, specs in SCHOOL_TREE.items():
                    if spec in specs:
                        parent = sch
                        break
                if parent and build.schools.get(parent, 0) > 0:
                    s_id = SAVEGAME_SCHOOL_IDS.get(parent, 0)
                    sub_id = SAVEGAME_SUBTYPE_IDS.get(spec, 0)
                    ability_tuples.append((s_id, sub_id, rank))

        # Write up to 10 slots and pad remaining with 0xFF
        for slot_idx in range(10):
            slot_off = P_new + 144 + (slot_idx * 3)
            if slot_idx < len(ability_tuples):
                t, s, r = ability_tuples[slot_idx]
                new_payload[slot_off : slot_off + 3] = bytes([t, s, r])
            else:
                new_payload[slot_off : slot_off + 3] = b"\xff\xff\xff"

        # 8. Safe Unequip Routine (Zero out Avatar Slots 0..7)
        if unequip_gear:
            for slot_idx in range(8):
                item_rec_off = P_new + 232 + (slot_idx * 10)
                # Zero out ItemID (2B), Count (2B), and Instance (2B)
                struct.pack_into("<HHH", new_payload, item_rec_off + 3, 0, 0, 0)

        # 9. Recompress with zlib and Update Container Header
        compressed = zlib.compress(bytes(new_payload), level=9)
        header = bytearray(raw[:36])
        struct.pack_into("<H", header, 0x1A, len(compressed))
        struct.pack_into("<I", header, 0x20, len(new_payload))

        # Create .bak backup if target file exists
        if os.path.exists(out_file):
            shutil.copy2(out_file, out_file + ".bak")

        # Write output file
        with open(out_file, "wb") as f:
            f.write(header + compressed)

        return out_file
