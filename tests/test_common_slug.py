from secretary.common.slug import NameResolver, slugify, transliterate


def test_transliterate():
    assert transliterate("Анна Щукина") == "Anna Shchukina"
    assert transliterate("Юлія Їжак") == "Yuliya Yizhak"
    assert transliterate("Жёлтый Ґанок, Євген") == "Zhyoltyy Ganok, Yevgen"
    assert transliterate("Hello 123") == "Hello 123"
    assert transliterate("объём") == "obyom"


def test_slugify():
    assert slugify("Анна Петрова", "user-1") == "anna-petrova"
    assert slugify("  John  O'Neil!! ", "f") == "john-oneil"
    assert slugify("Мар'яна", "f") == "maryana"
    assert slugify("Café Déjà", "f") == "cafe-deja"
    assert slugify("😀 ★", "user-42") == "user-42"
    assert slugify("", "user-7") == "user-7"


def test_slugify_windows_reserved_names():
    for name in ["con", "CON", "prn", "Aux", "nul", "com1", "COM9", "lpt1", "lpt9"]:
        assert slugify(name, "f") == name.lower() + "-1"
    assert slugify("Кон", "f") == "kon"
    assert slugify("con man", "f") == "con-man"
    assert slugify("com10", "f") == "com10"
    assert slugify("com0", "f") == "com0"
    assert slugify("", "nul") == "nul-1"


def test_slugify_cut():
    s = slugify("alpha bravo charlie delta echo foxtrot golf", "f")
    assert len(s) <= 40 and s == "alpha-bravo-charlie-delta-echo-foxtrot"
    assert slugify("a" * 50, "f") == "a" * 40
    exact = "abcd-" * 7 + "abcde"         # exactly 40 chars, next char is a '-' boundary
    assert slugify(exact + " zzz", "f") == exact


ANNA, IVAN, BORIS = 482910377, 482910378, 731004582
ENTRIES = {
    ANNA: ["Anna Petrova", "anna_p", "Anya"],
    IVAN: ["Иван Сидоров", "vanya"],
    BORIS: ["Boris Britva", "boris"],
}


def test_resolver_exact():
    r = NameResolver(ENTRIES)
    assert r.resolve("anna petrova")[0].score == 100
    m = r.resolve("@anna_p")[0]
    assert (m.key, m.label, m.score) == (ANNA, "anna_p", 100)
    assert r.resolve("ANYA")[0].key == ANNA
    assert r.resolve("Ivan Sidorov")[0].key == IVAN      # Latin query, Cyrillic label
    assert r.resolve("Ivan Sidorov")[0].score == 100
    assert r.resolve("Анна Петрова")[0].key == ANNA     # Cyrillic query, Latin label
    assert r.resolve("boris")[0].key == BORIS                    # username


def test_resolver_fuzzy():
    r = NameResolver(ENTRIES)
    res = r.resolve("Ana Petrva")
    assert res[0].key == ANNA and 60 <= res[0].score < 100
    assert r.resolve("Сидоров")[0].key == IVAN
    assert r.resolve("zzzzqqq") == []
    assert r.resolve("") == []
    assert len(r.resolve("a", limit=1, min_score=0)) == 1
    scores = [m.score for m in r.resolve("anna", min_score=0)]
    assert scores == sorted(scores, reverse=True)


def test_resolver_by_id_exact_only():
    r = NameResolver(ENTRIES)
    assert [(m.key, m.score) for m in r.resolve("482910377")] == [(ANNA, 100.0)]
    assert r.resolve("48291037") == []          # similar digits never fuzzy-match an id


def test_resolver_namesakes_stay_distinct():
    r = NameResolver({1: ["Anna"], 2: ["Anna"]})
    assert sorted(m.key for m in r.resolve("anna")) == [1, 2]
