# -*- coding: utf-8 -*-
"""Тесты библиотеки визуальных стилей gs_styles (без сети)."""  # noqa: D400
import contextlib
import io as _io
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shorts_bot.infra import gs_config
from shorts_bot.content import gs_styles

EXPECTED_IDS = [
    "pixar-3d", "soft-2d", "flat-2d", "cinematic-3d",
    "netflix-kids", "realistic-3d", "pastel-digital",
    "neon-cyberpunk", "watercolor", "retro-poster", "claymation",
    "comic-ink", "isometric-3d", "macro-photo",
]
NEW_IDS = EXPECTED_IDS[7:]


def _write(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _capture_stdout(fn):
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn()
    return result, buf.getvalue()


class _FakeRng:
    def __init__(self):
        self.pools = []

    def choice(self, seq):
        self.pools.append(list(seq))
        return seq[0]


class TestLoadStyles(unittest.TestCase):
    def test_repo_styles_json_schema(self):
        raw = json.loads(gs_styles.STYLES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw.get("version"), 1)
        styles = raw.get("styles")
        self.assertIsInstance(styles, list)
        self.assertEqual([s["id"] for s in styles], EXPECTED_IDS)
        for s in styles:
            self.assertTrue(s["id"].strip())
            self.assertTrue(s["title"].strip())
            self.assertTrue(s["visual"].strip())
            self.assertIsInstance(s["niches"], list)
            self.assertTrue(s["niches"])
            for n in s["niches"]:
                self.assertIsInstance(n, str)
                self.assertEqual(n, n.strip().lower())

    def test_load_from_repo_file(self):
        styles = gs_styles.load_styles()
        self.assertEqual([s["id"] for s in styles], EXPECTED_IDS)
        for s in styles:
            self.assertEqual(set(s.keys()), {"id", "title", "visual", "niches"})
            self.assertIsInstance(s["niches"], list)

    def test_fallback_covers_config_visuals(self):
        visuals = {s["visual"] for s in gs_styles.FALLBACK_STYLES}
        self.assertEqual(visuals, set(gs_config.STYLES))
        self.assertEqual([s["id"] for s in gs_styles.FALLBACK_STYLES], EXPECTED_IDS)

    def test_load_matches_fallback_for_repo_file(self):
        self.assertEqual(gs_styles.load_styles(), gs_styles.FALLBACK_STYLES)

    def test_missing_file_returns_fallback_with_warning(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "nope.json")
            styles, out = _capture_stdout(lambda: gs_styles.load_styles(missing))
        self.assertEqual(styles, gs_styles.FALLBACK_STYLES)
        self.assertIn("[gs_styles] ВНИМАНИЕ", out)
        self.assertIn("не найден", out)

    def test_corrupt_json_returns_fallback_with_warning(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.json"
            p.write_text("{это не json", encoding="utf-8")
            styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
        self.assertEqual(styles, gs_styles.FALLBACK_STYLES)
        self.assertIn("ошибка чтения", out)

    def test_empty_styles_returns_fallback_with_warning(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "empty.json", {"styles": []})
            styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
        self.assertEqual(styles, gs_styles.FALLBACK_STYLES)
        self.assertIn("нет валидных стилей", out)

    def test_no_valid_entries_returns_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "bad_entries.json",
                       {"styles": [{"id": "x"}, "str", {"visual": "v"}]})
            styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
        self.assertEqual(styles, gs_styles.FALLBACK_STYLES)
        self.assertIn("нет валидных стилей", out)

    def test_plain_list_format_supported(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "list.json",
                       [{"id": "one", "visual": "визуал один"}])
            styles = gs_styles.load_styles(p)
        self.assertEqual(styles, [
            {"id": "one", "title": "one", "visual": "визуал один", "niches": []},
        ])

    def test_normalize_drops_dupes_and_normalizes_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "custom.json", {"styles": [
                {"id": " a ", "title": " A ", "visual": " v1 ", "niches": ["Кот ", " "],
                 },
                {"id": "a", "visual": "dup"},
                {"id": "b", "visual": "v2", "niches": "не список"},
                {"id": "", "visual": "v3"},
            ]})
            styles = gs_styles.load_styles(p)
        self.assertEqual(styles, [
            {"id": "a", "title": "A", "visual": "v1", "niches": ["кот"]},
            {"id": "b", "title": "b", "visual": "v2", "niches": []},
        ])

    def test_repo_styles_extra_validation(self):
        raw = json.loads(gs_styles.STYLES_PATH.read_text(encoding="utf-8"))
        styles = raw["styles"]
        ids = [s["id"] for s in styles]
        self.assertEqual(len(ids), len(set(ids)), "id стилей должны быть уникальны")
        self.assertGreaterEqual(len(styles), 10)
        for s in styles:
            self.assertEqual(set(s.keys()), {"id", "title", "visual", "niches"})
            self.assertGreaterEqual(len(s["title"]), 2)
            self.assertGreaterEqual(len(s["visual"]), 20)
            self.assertEqual(len(s["niches"]), len(set(s["niches"])),
                             f"{s['id']}: повторы в niches")
            for n in s["niches"]:
                self.assertGreaterEqual(len(n), 3)

    def test_new_templates_present_in_file_and_fallback(self):
        loaded = gs_styles.load_styles()
        by_id = {s["id"]: s for s in loaded}
        self.assertEqual([i for i in NEW_IDS if i in by_id], NEW_IDS)
        fallback_by_id = {s["id"]: s for s in gs_styles.FALLBACK_STYLES}
        for sid in NEW_IDS:
            self.assertEqual(by_id[sid], fallback_by_id[sid], sid)
            self.assertIn(by_id[sid]["visual"], gs_config.STYLES, sid)
            self.assertNotEqual(by_id[sid]["title"], sid, sid)

    def test_fallback_returns_fresh_copies(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "nope.json")
            a = gs_styles.load_styles(missing)
            a[0]["niches"].append("x")
            a[0]["title"] = "changed"
            b = gs_styles.load_styles(missing)
        self.assertNotIn("x", b[0]["niches"])
        self.assertNotEqual(b[0]["title"], "changed")


class TestChooseStyle(unittest.TestCase):
    def setUp(self):
        gs_styles.reset_last_choice()
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PROMPT_STYLE", None)

    def test_auto_matches_niches(self):
        cases = {
            "Интересные факты о котах": "pixar-3d",
            "Как работает интернет и компьютер": "flat-2d",
            "Чёрные дыры в космосе": "soft-2d",
            "Древний город и его история": "cinematic-3d",
            "Почему школа так устроена": "netflix-kids",
            "Как работает мозг человека": "realistic-3d",
            "Что такое эмоции и чувства": "pastel-digital",
        }
        for topic, expected in cases.items():
            with self.subTest(topic=topic):
                chosen = gs_styles.choose_style(topic, mode="auto",
                                                rng=random.Random(1))
                self.assertEqual(chosen["id"], expected)
                self.assertEqual(gs_styles.last_choice()["mode"], "auto")

    def test_auto_best_score_wins(self):
        topic = "История древнего города и архитектура"
        chosen = gs_styles.choose_style(topic, mode="auto", rng=random.Random(0))
        self.assertEqual(chosen["id"], "cinematic-3d")

    def test_auto_is_default_when_env_unset(self):
        chosen = gs_styles.choose_style("Интересные факты о котах")
        self.assertEqual(chosen["id"], "pixar-3d")
        self.assertEqual(gs_styles.last_choice()["mode"], "auto")

    def test_auto_never_repeats_last_style(self):
        topic = "Интересные факты о котах"
        for seed in range(20):
            chosen = gs_styles.choose_style(
                topic, mode="auto", last_id="pixar-3d", rng=random.Random(seed))
            self.assertNotEqual(chosen["id"], "pixar-3d")

    def test_auto_no_match_picks_from_all_except_last(self):
        ids = set()
        for seed in range(30):
            chosen = gs_styles.choose_style(
                "абракадабра", mode="auto", last_id="soft-2d",
                rng=random.Random(seed))
            self.assertNotEqual(chosen["id"], "soft-2d")
            ids.add(chosen["id"])
        self.assertGreater(len(ids), 1)

    def test_auto_last_id_not_in_library_is_harmless(self):
        chosen = gs_styles.choose_style(
            "Интересные факты о котах", mode="auto", last_id="unknown-id",
            rng=random.Random(0))
        self.assertEqual(chosen["id"], "pixar-3d")

    def test_auto_single_style_library_returns_it_even_if_last(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "one.json",
                       {"styles": [{"id": "only", "visual": "v"}]})
            chosen = gs_styles.choose_style(
                "тема", mode="auto", last_id="only", rng=random.Random(0), path=p)
        self.assertEqual(chosen["id"], "only")

    def test_random_mode_ignores_topic_and_last(self):
        fake = _FakeRng()
        chosen = gs_styles.choose_style(
            "Интересные факты о котах", mode="random", last_id="pixar-3d",
            rng=fake)
        self.assertEqual(len(fake.pools[0]), len(EXPECTED_IDS))
        self.assertEqual(chosen["id"], "pixar-3d")  # last не исключается
        self.assertEqual(gs_styles.last_choice()["mode"], "random")

    def test_auto_matches_new_style_niches(self):
        cases = {
            "Будущее нейросетей и роботов": "neon-cyberpunk",
            "Путешествие на остров: закат и пейзаж": "watercolor",
            "История ретро-плаката и моды": "retro-poster",
            "Лепка из пластилина своими руками": "claymation",
            "Как стать чемпионом: спорт и футбол": "comic-ink",
            "Деньги, финансы и инвестиции": "isometric-3d",
            "Макросъёмка капли росы": "macro-photo",
        }
        for topic, expected in cases.items():
            with self.subTest(topic=topic):
                chosen = gs_styles.choose_style(topic, mode="auto",
                                                rng=random.Random(1))
                self.assertEqual(chosen["id"], expected)
                self.assertEqual(gs_styles.last_choice()["mode"], "auto")

    def test_new_style_available_for_fixed_id(self):
        for sid in NEW_IDS:
            chosen = gs_styles.choose_style("любая тема", mode=sid)
            self.assertEqual(chosen["id"], sid)
            self.assertEqual(gs_styles.last_choice()["mode"], sid)
        chosen = gs_styles.choose_style("тема", mode="WATERCOLOR")
        self.assertEqual(chosen["id"], "watercolor")

    def test_unknown_id_warning_lists_new_styles(self):
        _chosen, out = _capture_stdout(lambda: gs_styles.choose_style(
            "Интересные факты о котах", mode="no-such-style",
            rng=random.Random(0)))
        for sid in NEW_IDS:
            self.assertIn(sid, out)

    def test_normalize_strips_duplicate_niches(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "dupniches.json", {"styles": [
                {"id": "x", "visual": "v", "niches": [" Кот ", "кот", "", "  ", "пёс"]},
                {"id": "y", "visual": "v", "niches": [123, "  пёс "]},
            ]})
            styles = gs_styles.load_styles(p)
        self.assertEqual(styles[0]["niches"], ["кот", "пёс"])
        self.assertEqual(styles[1]["niches"], ["123", "пёс"])

    def test_fixed_id_mode(self):
        chosen = gs_styles.choose_style("любая тема", mode="flat-2d",
                                        rng=random.Random(0))
        self.assertEqual(chosen["id"], "flat-2d")
        self.assertIn("флэт-дизайн", chosen["visual"])
        self.assertEqual(gs_styles.last_choice(),
                         {"id": "flat-2d", "title": "Флэт-дизайн",
                          "mode": "flat-2d"})

    def test_fixed_id_mode_case_insensitive(self):
        chosen = gs_styles.choose_style("тема", mode="FLAT-2D")
        self.assertEqual(chosen["id"], "flat-2d")
        self.assertEqual(gs_styles.last_choice()["mode"], "flat-2d")

    def test_unknown_id_falls_back_to_auto_with_warning(self):
        chosen, out = _capture_stdout(lambda: gs_styles.choose_style(
            "Интересные факты о котах", mode="no-such-style",
            rng=random.Random(0)))
        self.assertEqual(chosen["id"], "pixar-3d")
        self.assertEqual(gs_styles.last_choice()["mode"], "auto")
        self.assertIn("неизвестный стиль", out)
        self.assertIn("no-such-style", out)

    def test_env_prompt_style_read_at_call_time(self):
        os.environ["PROMPT_STYLE"] = "netflix-kids"
        self.assertEqual(gs_styles.choose_style("любая тема")["id"],
                         "netflix-kids")
        self.assertEqual(gs_styles.last_choice()["mode"], "netflix-kids")
        os.environ["PROMPT_STYLE"] = "random"
        chosen = gs_styles.choose_style("любая тема", rng=random.Random(0))
        self.assertIn(chosen["id"], EXPECTED_IDS)
        self.assertEqual(gs_styles.last_choice()["mode"], "random")

    def test_env_blank_means_auto(self):
        os.environ["PROMPT_STYLE"] = "   "
        chosen = gs_styles.choose_style("Интересные факты о котах",
                                        rng=random.Random(0))
        self.assertEqual(chosen["id"], "pixar-3d")
        self.assertEqual(gs_styles.last_choice()["mode"], "auto")

    def test_explicit_mode_overrides_env(self):
        os.environ["PROMPT_STYLE"] = "netflix-kids"
        chosen = gs_styles.choose_style("тема", mode="auto",
                                        rng=random.Random(0))
        self.assertEqual(gs_styles.last_choice()["mode"], "auto")
        self.assertIn(chosen["id"], EXPECTED_IDS)

    def test_choose_style_uses_rng_pool(self):
        fake = _FakeRng()
        chosen = gs_styles.choose_style(
            "Интересные факты о котах", mode="auto", last_id="pixar-3d",
            rng=fake)
        pool_ids = [s["id"] for s in fake.pools[0]]
        self.assertNotIn("pixar-3d", pool_ids)
        self.assertEqual(len(pool_ids), len(EXPECTED_IDS) - 1)
        self.assertEqual(chosen["id"], pool_ids[0])

    def test_choose_style_custom_path(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d) / "two.json", {"styles": [
                {"id": "cat", "title": "Кот", "visual": "v-cat", "niches": ["кот"]},
                {"id": "dog", "title": "Пёс", "visual": "v-dog", "niches": ["собак"]},
            ]})
            chosen = gs_styles.choose_style("История про собак", mode="auto",
                                            rng=random.Random(0), path=p)
        self.assertEqual(chosen, {"id": "dog", "title": "Пёс",
                                  "visual": "v-dog", "niches": ["собак"]})

    def test_returns_copy_not_internal(self):
        chosen = gs_styles.choose_style("любая тема", mode="pixar-3d")
        chosen["niches"].append("zzz")
        chosen["visual"] = "changed"
        again = gs_styles.choose_style("любая тема", mode="pixar-3d")
        self.assertNotIn("zzz", again["niches"])
        self.assertNotEqual(again["visual"], "changed")

    def test_last_choice_lifecycle(self):
        self.assertIsNone(gs_styles.last_choice())
        gs_styles.choose_style("тема", mode="soft-2d")
        snap = gs_styles.last_choice()
        self.assertEqual(snap["id"], "soft-2d")
        snap["id"] = "hacked"
        self.assertEqual(gs_styles.last_choice()["id"], "soft-2d")
        gs_styles.reset_last_choice()
        self.assertIsNone(gs_styles.last_choice())


if __name__ == "__main__":
    unittest.main()
