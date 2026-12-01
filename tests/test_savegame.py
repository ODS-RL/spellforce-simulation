"""Tests for the SpellForce 1 savegame parser/editor (sfengine.io).

Tests that need real saves read them from the folder named by the
``PATH_SFSAVES`` environment variable and are skipped when it is unset.
Expected values come from the in-game character sheets and from the
controlled Wild Fox save pairs (AUTOSAVE / Sold / Unequip).

Run with ``python -m unittest discover tests`` (or ``pytest``).
"""

import os
import unittest
import zlib

from pathlib import Path

from sfengine.core.models import CharacterBuild
from sfengine.io import sfproto1 as proto
from sfengine.io.savegame import (
    ItemRecord,
    Avatar,
    Savegame,
    SavegameHandler,
    build_from_avatar,
    encode_abilities,
)
from sfengine.io.sfsave import check_save

SAVES_DIR = (
    Path(os.environ["PATH_SFSAVES"]) if "PATH_SFSAVES" in os.environ else None
)

# file stem -> expected (name, level, xp, attributes, (gold, silver, copper))
KNOWN_SAVES: dict[
    str, tuple[str, int, int, list[int], tuple[int, int, int]]
] = {
    "Nake~AUTOSAVE": ("Nake", 1, 0, [25, 25, 25, 40, 30, 25, 35], (0, 0, 470)),
    "Wild Fox~AUTOSAVE": (
        "Wild Fox",
        9,
        6561,
        [30, 30, 45, 25, 35, 35, 45],
        (5, 1042, 71808),
    ),
    "Wild Fox~Sold": (
        "Wild Fox",
        9,
        6561,
        [30, 30, 45, 25, 35, 35, 45],
        (5, 1310, 72841),
    ),
    "Wild Fox~Unequip": (
        "Wild Fox",
        9,
        6561,
        [30, 30, 45, 25, 35, 35, 45],
        (4, 93, 97),
    ),
    "Death Knight~AUTOSAVE": (
        "Death Knight",
        50,
        3072913,
        [25, 25, 26, 80, 112, 112, 70],
        (75901, 88009, 308),
    ),
}


def _save_path(stem: str) -> Path:
    path = SAVES_DIR / f"{stem}.sav"
    if not path.exists():
        raise unittest.SkipTest(f"{path.name} not in PATH_SFSAVES")
    return path


class AbilityEncodingTests(unittest.TestCase):
    """Pure logic, no save files needed."""

    def test_new_build_groups_school_then_specializations(self) -> None:
        build = CharacterBuild(level=10)
        build.schools["Black Magic"] = 4
        build.specializations["Death"] = 4
        build.schools["White Magic"] = 3
        slots = encode_abilities(build)
        trained = [s for s in slots if s != proto.EMPTY_ABILITY]
        self.assertEqual(trained, [(4, 0, 3), (7, 0, 4), (7, 1, 4)])
        self.assertEqual(len(slots), proto.ABILITY_SLOTS)

    def test_existing_slot_order_is_kept(self) -> None:
        current = [(2, 0, 20), (7, 0, 10), (2, 4, 20)]
        current += [proto.EMPTY_ABILITY] * 7
        build = CharacterBuild(level=50)
        build.schools["Heavy Combat Arts"] = 20
        build.specializations["Shields"] = 20
        build.schools["Black Magic"] = 12
        slots = encode_abilities(build, current)
        self.assertEqual(slots[:3], [(2, 0, 20), (7, 0, 12), (2, 4, 20)])

    def test_too_many_abilities_rejected(self) -> None:
        build = CharacterBuild(level=50)
        for school in build.schools:
            build.schools[school] = 1
        build.specializations.update(
            {"Fire": 1, "Ice": 1, "Earth": 1, "Life": 1}
        )
        with self.assertRaises(ValueError):
            encode_abilities(build)

    def test_specialization_without_school_rejected(self) -> None:
        build = CharacterBuild(level=5)
        build.specializations["Fire"] = 2
        with self.assertRaises(ValueError):
            encode_abilities(build)

    def test_name_buffer_limits(self) -> None:
        avatar = Avatar.__new__(Avatar)
        avatar.name = "x" * proto.NAME_MAX_CHARS
        self.assertEqual(len(avatar.name_raw), proto.NAME_BUFFER_SIZE)
        with self.assertRaises(ValueError):
            avatar.name = "x" * (proto.NAME_MAX_CHARS + 1)


@unittest.skipIf(SAVES_DIR is None, "PATH_SFSAVES is not set")
class RealSaveTests(unittest.TestCase):
    def test_round_trip_every_save(self) -> None:
        saves = sorted(SAVES_DIR.glob("*.sav"))
        self.assertTrue(saves, "PATH_SFSAVES contains no .sav files")
        for path in saves:
            with self.subTest(save=path.name):
                raw = path.read_bytes()
                save = Savegame.from_bytes(raw)
                self.assertEqual(save.payload(), zlib.decompress(raw[36:]))
                again = Savegame.from_bytes(save.to_bytes())
                self.assertEqual(again.payload(), save.payload())
                self.assertEqual(again.header.file_type, proto.FILE_TYPE_ID)
                # spent + free == level budget in every game-written save
                problems = [p for p in check_save(save) if "FREE_POINTS" in p]
                self.assertEqual(problems, [])

    def test_known_values(self) -> None:
        for stem, (name, level, xp, attrs, money) in KNOWN_SAVES.items():
            with self.subTest(save=stem):
                avatar = Savegame.from_file(_save_path(stem)).avatar
                self.assertEqual(avatar.name, name)
                self.assertEqual(avatar.level, level)
                self.assertEqual(avatar.experience, xp)
                self.assertEqual(avatar.attributes, attrs)
                self.assertEqual(
                    (avatar.gold, avatar.silver, avatar.copper), money
                )

    def test_free_points_match_in_game_values(self) -> None:
        """Unspent (skill, attribute) points as shown in-game."""
        expected = {
            "Death Knight~Death Knight 43 Lblade 18 Necro 10": (30, 10),
            "Death Knight~Death Knight 50 Lblade 18 Necro 10": (44, 45),
            "Death Knight~AUTOSAVE": (0, 0),
        }
        for stem, free in expected.items():
            with self.subTest(save=stem):
                avatar = Savegame.from_file(_save_path(stem)).avatar
                self.assertEqual(
                    (avatar.skill_points_free, avatar.stat_points_free), free
                )

    def test_reinject_recomputes_free_points_identically(self) -> None:
        stem = "Death Knight~Death Knight 50 Lblade 18 Necro 10"
        save = Savegame.from_file(_save_path(stem))
        original = save.payload()
        SavegameHandler.apply_build(
            save, build_from_avatar(save.avatar), unequip_gear=False
        )
        self.assertEqual(save.payload(), original)

    def test_level_up_leaves_points_to_distribute(self) -> None:
        save = Savegame.from_file(_save_path("Nake~AUTOSAVE"))
        build = build_from_avatar(save.avatar)
        build.level = 50
        SavegameHandler.apply_build(save, build, experience=3072913)
        # Nake spent 30 attribute and 2 skill points at level 1
        self.assertEqual(save.avatar.stat_points_free, 275 - 30)
        self.assertEqual(save.avatar.skill_points_free, 100 - 2)

    def test_unequip_matches_the_game(self) -> None:
        """Sold (3 items equipped) -> Unequip (same items in cells 0..2)."""
        sold = Savegame.from_file(_save_path("Wild Fox~Sold"))
        unequipped = Savegame.from_file(_save_path("Wild Fox~Unequip"))
        self.assertEqual(sold.unequip_all(), 3)
        self.assertEqual(sold.records, unequipped.records)

    def test_reinjecting_own_build_is_a_no_op(self) -> None:
        for stem in KNOWN_SAVES:
            with self.subTest(save=stem):
                save = Savegame.from_file(_save_path(stem))
                original = save.payload()
                SavegameHandler.apply_build(
                    save, build_from_avatar(save.avatar), unequip_gear=False
                )
                self.assertEqual(save.payload(), original)

    def test_money_edit_touches_only_money(self) -> None:
        save = Savegame.from_file(_save_path("Wild Fox~AUTOSAVE"))
        before = save.avatar.pack(len(save.records))
        SavegameHandler.apply_build(
            save,
            build_from_avatar(save.avatar),
            unequip_gear=False,
            money=(100, 2, 3),
        )
        after = save.avatar.pack(len(save.records))
        changed = {i for i in range(len(before)) if before[i] != after[i]}
        money_bytes = set(range(proto.OFF_COPPER, proto.OFF_COPPER + 12))
        self.assertTrue(changed)
        self.assertLessEqual(changed, money_bytes)

    def test_respec_removes_orphaned_combat_abilities(self) -> None:
        save = Savegame.from_file(_save_path("Death Knight~AUTOSAVE"))
        build = CharacterBuild(name="Shadow Priest", level=50)
        build.invested_attributes.update(
            {"Stamina": 25, "Intelligence": 105, "Wisdom": 75, "Charisma": 70}
        )
        build.schools.update(
            {"White Magic": 18, "Black Magic": 20, "Mind Magic": 12}
        )
        build.specializations.update({"Life": 18, "Death": 20, "Defensive": 12})
        changes = SavegameHandler.apply_build(save, build)
        self.assertEqual(changes.added, [])
        self.assertEqual(
            sorted(r.item_id for r in changes.removed),
            [3207, 3207, 3208, 3208, 3209, 3209, 3210, 7314, 7314, 7315, 7315],
        )
        self.assertEqual(save.records_in(proto.CONTAINER_EQUIPMENT), [])
        reparsed = Savegame.from_bytes(save.to_bytes())
        self.assertEqual(check_save(reparsed), [])
        self.assertEqual(reparsed.avatar.name, "Shadow Priest")

    def test_level_change_requires_experience(self) -> None:
        save = Savegame.from_file(_save_path("Nake~AUTOSAVE"))
        build = build_from_avatar(save.avatar)
        build.level = 2
        with self.assertRaises(ValueError):
            SavegameHandler.apply_build(save, build)
        SavegameHandler.apply_build(save, build, experience=1000)
        self.assertEqual((save.avatar.level, save.avatar.experience), (2, 1000))

    def test_file_identity_shifts_anchor(self) -> None:
        save = Savegame.from_file(_save_path("Nake~AUTOSAVE"))
        save.set_file_identity("out/Some Longer Name~Test.sav")
        self.assertEqual(save.slot_label, "Some Longer Name~Test")
        self.assertTrue(save.save_path.endswith("\\Some Longer Name~Test.sav"))
        reparsed = Savegame.from_bytes(save.to_bytes())
        self.assertEqual(reparsed.anchor, save.anchor)
        self.assertEqual(reparsed.avatar.name, "Nake")


def _strip_tags(records: list[ItemRecord]) -> list[tuple[int, int, int, int]]:
    """Record content without the per-save tag bytes (rewritten each save)."""
    return [(r.container, r.slot, r.item_id, r.quantity) for r in records]


@unittest.skipIf(SAVES_DIR is None, "PATH_SFSAVES is not set")
class CombatAbilitySeriesTests(unittest.TestCase):
    """Nake L50 rank-up series (``melee-ranged``), one ability per save.

    Injecting the next save's build into the previous save must reproduce
    what the game wrote: the same avatar and the same item records.
    """

    # Consecutive saves where the game only appended the new ability.
    EXACT_PAIRS: tuple[tuple[str, str], ...] = (
        ("Berserk", "Berserk-Blessing"),
        ("Berserk-Blessing", "Berserk-Blessing-Shelter"),
        ("Berserk-Blessing-Shelter", "Berserk-Durability"),
        ("Berserk-Durability", "Shift-Life"),
        ("Shift-Life", "Critical-Hits"),
        ("Critical-Hits", "Berserk-Trueshot"),
        ("Berserk-Trueshot", "Berserk-Trueshot-Steelskin"),
        ("Berserk-Trueshot-Steelskin", "Berserk-Trueshot-Salvo"),
        ("Berserk-War-Cry-Patronize", "Berserk-War-Cry-Endurance"),
        ("War-Cry-Shift-Life", "War-Cry-Riposte"),
    )
    # Pairs where the game also wrote empty placeholder records and chose
    # other slots; only the set of abilities is compared.
    SET_PAIRS: tuple[tuple[str, str], ...] = (
        ("Berserk-Trueshot-Salvo", "Berserk-Trueshot-War-Cry"),
        ("Berserk-Trueshot-War-Cry", "Berserk-War-Cry-Benefactions"),
        ("Berserk-War-Cry-Benefactions", "Berserk-War-Cry-Patronize"),
    )

    def _load(self, step: str) -> Savegame:
        path = SAVES_DIR / "melee-ranged" / f"Nake~{step}.sav"
        if not path.exists():
            raise unittest.SkipTest(f"melee-ranged/{path.name} missing")
        return Savegame.from_file(path)

    def _rank_up(self, before: str, after: str) -> tuple[Savegame, Savegame]:
        save, target = self._load(before), self._load(after)
        SavegameHandler.apply_build(
            save, build_from_avatar(target.avatar), unequip_gear=False
        )
        save.avatar.timestamp = target.avatar.timestamp
        self.assertEqual(save.avatar, target.avatar)
        return save, target

    def test_rank_ups_match_the_game(self) -> None:
        for before, after in self.EXACT_PAIRS:
            with self.subTest(before=before, after=after):
                save, target = self._rank_up(before, after)
                self.assertEqual(
                    _strip_tags(save.records), _strip_tags(target.records)
                )

    def test_rank_ups_grant_the_same_abilities(self) -> None:
        for before, after in self.SET_PAIRS:
            with self.subTest(before=before, after=after):
                save, target = self._rank_up(before, after)
                ids = {
                    r.item_id
                    for r in save.records_in(proto.CONTAINER_SPELLBOOK)
                    if r.item_id
                }
                game_ids = {
                    r.item_id
                    for r in target.records_in(proto.CONTAINER_SPELLBOOK)
                    if r.item_id
                }
                self.assertEqual(ids, game_ids)

    def test_series_saves_are_consistent(self) -> None:
        for path in sorted((SAVES_DIR / "melee-ranged").glob("*.sav")):
            with self.subTest(save=path.name):
                self.assertEqual(check_save(Savegame.from_file(path)), [])

    def test_shift_life_survives_while_either_school_grants_it(self) -> None:
        save = self._load("Critical-Hits")  # LCA 17: ... Shift Life, Crit
        build = build_from_avatar(save.avatar)
        build.schools["Light Combat Arts"] = 15
        build.schools["Heavy Combat Arts"] = 14
        changes = SavegameHandler.apply_build(
            save, build, unequip_gear=False, experience=None
        )
        self.assertEqual([r.item_id for r in changes.removed], [7316])
        book = {r.item_id for r in save.records_in(proto.CONTAINER_SPELLBOOK)}
        self.assertIn(7315, book)  # Shift Life stays (LCA 15, HCA 14)
        self.assertLessEqual({3207, 3208, 3209, 3210}, book)  # HCA granted
        self.assertNotIn(7314, book)  # Riposte needs HCA 17


if __name__ == "__main__":
    unittest.main()
