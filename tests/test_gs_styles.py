# -*- coding: utf-8 -*-
"""Тесты библиотеки визуальных стилей gs_styles (без сети)."""  # noqa: D400
import contextlib
import io as _io
import json
import random
from pathlib import Path

import pytest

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


@pytest.fixture(autouse=True)
def _clean_style_state(monkeypatch):
    """Каждый тест начинается с чистой истории выбора и без PROMPT_STYLE."""
    gs_styles.reset_last_choice()
    monkeypatch.delenv("PROMPT_STYLE", raising=False)
    yield
    gs_styles.reset_last_choice()


# --- Загрузка и валидация библиотеки стилей --------------------------------

def test_repo_styles_json_schema():
    raw = json.loads(gs_styles.STYLES_PATH.read_text(encoding="utf-8"))
    assert raw.get("version") == 1
    styles = raw.get("styles")
    assert isinstance(styles, list)
    assert [s["id"] for s in styles] == EXPECTED_IDS
    for s in styles:
        assert s["id"].strip()
        assert s["title"].strip()
        assert s["visual"].strip()
        assert isinstance(s["niches"], list)
        assert s["niches"]
        for n in s["niches"]:
            assert isinstance(n, str)
            assert n == n.strip().lower()


def test_load_from_repo_file():
    styles = gs_styles.load_styles()
    assert [s["id"] for s in styles] == EXPECTED_IDS
    for s in styles:
        assert set(s.keys()) == {"id", "title", "visual", "niches"}
        assert isinstance(s["niches"], list)


def test_fallback_covers_config_visuals():
    visuals = {s["visual"] for s in gs_styles.FALLBACK_STYLES}
    assert visuals == set(gs_config.STYLES)
    assert [s["id"] for s in gs_styles.FALLBACK_STYLES] == EXPECTED_IDS


def test_load_matches_fallback_for_repo_file():
    assert gs_styles.load_styles() == gs_styles.FALLBACK_STYLES


def test_missing_file_returns_fallback_with_warning(tmp_path):
    missing = str(tmp_path / "nope.json")
    styles, out = _capture_stdout(lambda: gs_styles.load_styles(missing))
    assert styles == gs_styles.FALLBACK_STYLES
    assert "[gs_styles] ВНИМАНИЕ" in out
    assert "не найден" in out


def test_corrupt_json_returns_fallback_with_warning(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{это не json", encoding="utf-8")
    styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
    assert styles == gs_styles.FALLBACK_STYLES
    assert "ошибка чтения" in out


def test_empty_styles_returns_fallback_with_warning(tmp_path):
    p = _write(tmp_path / "empty.json", {"styles": []})
    styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
    assert styles == gs_styles.FALLBACK_STYLES
    assert "нет валидных стилей" in out


def test_no_valid_entries_returns_fallback(tmp_path):
    p = _write(tmp_path / "bad_entries.json",
               {"styles": [{"id": "x"}, "str", {"visual": "v"}]})
    styles, out = _capture_stdout(lambda: gs_styles.load_styles(p))
    assert styles == gs_styles.FALLBACK_STYLES
    assert "нет валидных стилей" in out


def test_plain_list_format_supported(tmp_path):
    p = _write(tmp_path / "list.json", [{"id": "one", "visual": "визуал один"}])
    styles = gs_styles.load_styles(p)
    assert styles == [
        {"id": "one", "title": "one", "visual": "визуал один", "niches": []},
    ]


def test_normalize_drops_dupes_and_normalizes_fields(tmp_path):
    p = _write(tmp_path / "custom.json", {"styles": [
        {"id": " a ", "title": " A ", "visual": " v1 ", "niches": ["Кот ", " "],
         },
        {"id": "a", "visual": "dup"},
        {"id": "b", "visual": "v2", "niches": "не список"},
        {"id": "", "visual": "v3"},
    ]})
    styles = gs_styles.load_styles(p)
    assert styles == [
        {"id": "a", "title": "A", "visual": "v1", "niches": ["кот"]},
        {"id": "b", "title": "b", "visual": "v2", "niches": []},
    ]


def test_repo_styles_extra_validation():
    raw = json.loads(gs_styles.STYLES_PATH.read_text(encoding="utf-8"))
    styles = raw["styles"]
    ids = [s["id"] for s in styles]
    assert len(ids) == len(set(ids)), "id стилей должны быть уникальны"
    assert len(styles) >= 10
    for s in styles:
        assert set(s.keys()) == {"id", "title", "visual", "niches"}
        assert len(s["title"]) >= 2
        assert len(s["visual"]) >= 20
        assert len(s["niches"]) == len(set(s["niches"])), f"{s['id']}: повторы в niches"
        for n in s["niches"]:
            assert len(n) >= 3


def test_new_templates_present_in_file_and_fallback():
    loaded = gs_styles.load_styles()
    by_id = {s["id"]: s for s in loaded}
    assert [i for i in NEW_IDS if i in by_id] == NEW_IDS
    fallback_by_id = {s["id"]: s for s in gs_styles.FALLBACK_STYLES}
    for sid in NEW_IDS:
        assert by_id[sid] == fallback_by_id[sid], sid
        assert by_id[sid]["visual"] in gs_config.STYLES, sid
        assert by_id[sid]["title"] != sid, sid


def test_fallback_returns_fresh_copies(tmp_path):
    missing = str(tmp_path / "nope.json")
    a = gs_styles.load_styles(missing)
    a[0]["niches"].append("x")
    a[0]["title"] = "changed"
    b = gs_styles.load_styles(missing)
    assert "x" not in b[0]["niches"]
    assert b[0]["title"] != "changed"


# --- Автоподбор и режимы выбора ---------------------------------------------

@pytest.mark.parametrize("topic,expected", [
    ("Интересные факты о котах", "pixar-3d"),
    ("Как работает интернет и компьютер", "flat-2d"),
    ("Чёрные дыры в космосе", "soft-2d"),
    ("Древний город и его история", "cinematic-3d"),
    ("Почему школа так устроена", "netflix-kids"),
    ("Как работает мозг человека", "realistic-3d"),
    ("Что такое эмоции и чувства", "pastel-digital"),
])
def test_auto_matches_niches(topic, expected):
    chosen = gs_styles.choose_style(topic, mode="auto", rng=random.Random(1))
    assert chosen["id"] == expected
    assert gs_styles.last_choice()["mode"] == "auto"


def test_auto_best_score_wins():
    topic = "История древнего города и архитектура"
    chosen = gs_styles.choose_style(topic, mode="auto", rng=random.Random(0))
    assert chosen["id"] == "cinematic-3d"


def test_auto_is_default_when_env_unset():
    chosen = gs_styles.choose_style("Интересные факты о котах")
    assert chosen["id"] == "pixar-3d"
    assert gs_styles.last_choice()["mode"] == "auto"


def test_auto_never_repeats_last_style():
    topic = "Интересные факты о котах"
    for seed in range(20):
        chosen = gs_styles.choose_style(
            topic, mode="auto", last_id="pixar-3d", rng=random.Random(seed))
        assert chosen["id"] != "pixar-3d"


def test_auto_no_match_picks_from_all_except_last():
    ids = set()
    for seed in range(30):
        chosen = gs_styles.choose_style(
            "абракадабра", mode="auto", last_id="soft-2d",
            rng=random.Random(seed))
        assert chosen["id"] != "soft-2d"
        ids.add(chosen["id"])
    assert len(ids) > 1


def test_auto_last_id_not_in_library_is_harmless():
    chosen = gs_styles.choose_style(
        "Интересные факты о котах", mode="auto", last_id="unknown-id",
        rng=random.Random(0))
    assert chosen["id"] == "pixar-3d"


def test_auto_single_style_library_returns_it_even_if_last(tmp_path):
    p = _write(tmp_path / "one.json", {"styles": [{"id": "only", "visual": "v"}]})
    chosen = gs_styles.choose_style(
        "тема", mode="auto", last_id="only", rng=random.Random(0), path=p)
    assert chosen["id"] == "only"


def test_random_mode_ignores_topic_and_last():
    fake = _FakeRng()
    chosen = gs_styles.choose_style(
        "Интересные факты о котах", mode="random", last_id="pixar-3d",
        rng=fake)
    assert len(fake.pools[0]) == len(EXPECTED_IDS)
    assert chosen["id"] == "pixar-3d"  # last не исключается
    assert gs_styles.last_choice()["mode"] == "random"


@pytest.mark.parametrize("topic,expected", [
    ("Будущее нейросетей и роботов", "neon-cyberpunk"),
    ("Путешествие на остров: закат и пейзаж", "watercolor"),
    ("История ретро-плаката и моды", "retro-poster"),
    ("Лепка из пластилина своими руками", "claymation"),
    ("Как стать чемпионом: спорт и футбол", "comic-ink"),
    ("Деньги, финансы и инвестиции", "isometric-3d"),
    ("Макросъёмка капли росы", "macro-photo"),
])
def test_auto_matches_new_style_niches(topic, expected):
    chosen = gs_styles.choose_style(topic, mode="auto", rng=random.Random(1))
    assert chosen["id"] == expected
    assert gs_styles.last_choice()["mode"] == "auto"


@pytest.mark.parametrize("sid", NEW_IDS)
def test_new_style_available_for_fixed_id(sid):
    chosen = gs_styles.choose_style("любая тема", mode=sid)
    assert chosen["id"] == sid
    assert gs_styles.last_choice()["mode"] == sid


def test_new_style_fixed_id_case_insensitive():
    chosen = gs_styles.choose_style("тема", mode="WATERCOLOR")
    assert chosen["id"] == "watercolor"


def test_unknown_id_warning_lists_new_styles():
    _chosen, out = _capture_stdout(lambda: gs_styles.choose_style(
        "Интересные факты о котах", mode="no-such-style", rng=random.Random(0)))
    for sid in NEW_IDS:
        assert sid in out


def test_normalize_strips_duplicate_niches(tmp_path):
    p = _write(tmp_path / "dupniches.json", {"styles": [
        {"id": "x", "visual": "v", "niches": [" Кот ", "кот", "", "  ", "пёс"]},
        {"id": "y", "visual": "v", "niches": [123, "  пёс "]},
    ]})
    styles = gs_styles.load_styles(p)
    assert styles[0]["niches"] == ["кот", "пёс"]
    assert styles[1]["niches"] == ["123", "пёс"]


def test_fixed_id_mode():
    chosen = gs_styles.choose_style("любая тема", mode="flat-2d", rng=random.Random(0))
    assert chosen["id"] == "flat-2d"
    assert "флэт-дизайн" in chosen["visual"]
    assert gs_styles.last_choice() == {
        "id": "flat-2d", "title": "Флэт-дизайн", "mode": "flat-2d"}


def test_fixed_id_mode_case_insensitive():
    chosen = gs_styles.choose_style("тема", mode="FLAT-2D")
    assert chosen["id"] == "flat-2d"
    assert gs_styles.last_choice()["mode"] == "flat-2d"


def test_unknown_id_falls_back_to_auto_with_warning():
    chosen, out = _capture_stdout(lambda: gs_styles.choose_style(
        "Интересные факты о котах", mode="no-such-style", rng=random.Random(0)))
    assert chosen["id"] == "pixar-3d"
    assert gs_styles.last_choice()["mode"] == "auto"
    assert "неизвестный стиль" in out
    assert "no-such-style" in out


def test_env_prompt_style_read_at_call_time(monkeypatch):
    monkeypatch.setenv("PROMPT_STYLE", "netflix-kids")
    assert gs_styles.choose_style("любая тема")["id"] == "netflix-kids"
    assert gs_styles.last_choice()["mode"] == "netflix-kids"
    monkeypatch.setenv("PROMPT_STYLE", "random")
    chosen = gs_styles.choose_style("любая тема", rng=random.Random(0))
    assert chosen["id"] in EXPECTED_IDS
    assert gs_styles.last_choice()["mode"] == "random"


def test_env_blank_means_auto(monkeypatch):
    monkeypatch.setenv("PROMPT_STYLE", "   ")
    chosen = gs_styles.choose_style("Интересные факты о котах", rng=random.Random(0))
    assert chosen["id"] == "pixar-3d"
    assert gs_styles.last_choice()["mode"] == "auto"


def test_explicit_mode_overrides_env(monkeypatch):
    monkeypatch.setenv("PROMPT_STYLE", "netflix-kids")
    chosen = gs_styles.choose_style("тема", mode="auto", rng=random.Random(0))
    assert gs_styles.last_choice()["mode"] == "auto"
    assert chosen["id"] in EXPECTED_IDS


def test_choose_style_uses_rng_pool():
    fake = _FakeRng()
    chosen = gs_styles.choose_style(
        "Интересные факты о котах", mode="auto", last_id="pixar-3d", rng=fake)
    pool_ids = [s["id"] for s in fake.pools[0]]
    assert "pixar-3d" not in pool_ids
    assert len(pool_ids) == len(EXPECTED_IDS) - 1
    assert chosen["id"] == pool_ids[0]


def test_choose_style_custom_path(tmp_path):
    p = _write(tmp_path / "two.json", {"styles": [
        {"id": "cat", "title": "Кот", "visual": "v-cat", "niches": ["кот"]},
        {"id": "dog", "title": "Пёс", "visual": "v-dog", "niches": ["собак"]},
    ]})
    chosen = gs_styles.choose_style("История про собак", mode="auto",
                                    rng=random.Random(0), path=p)
    assert chosen == {"id": "dog", "title": "Пёс", "visual": "v-dog", "niches": ["собак"]}


def test_returns_copy_not_internal():
    chosen = gs_styles.choose_style("любая тема", mode="pixar-3d")
    chosen["niches"].append("zzz")
    chosen["visual"] = "changed"
    again = gs_styles.choose_style("любая тема", mode="pixar-3d")
    assert "zzz" not in again["niches"]
    assert again["visual"] != "changed"


def test_last_choice_lifecycle():
    assert gs_styles.last_choice() is None
    gs_styles.choose_style("тема", mode="soft-2d")
    snap = gs_styles.last_choice()
    assert snap["id"] == "soft-2d"
    snap["id"] = "hacked"
    assert gs_styles.last_choice()["id"] == "soft-2d"
    gs_styles.reset_last_choice()
    assert gs_styles.last_choice() is None
