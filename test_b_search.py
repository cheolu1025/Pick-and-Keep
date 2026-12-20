"""AI로 사진 찾기 (B): 한국어 검색어 → AI 라벨, 묶음 이름으로 찾기, 확신 낮은 라벨 거르기"""
import search_terms
import vault


def _photos():
    return [
        {"id": 1, "folder": "keep", "category": "nature", "uploaded_at": "2026-12-19",
         "labels": [{"name": "Sea", "confidence": 97.0}, {"name": "Sunset", "confidence": 91.0}]},
        {"id": 2, "folder": "hold", "category": "dog", "uploaded_at": "2026-12-18",
         "labels": [{"name": "Dog", "confidence": 98.0}, {"name": "Beach", "confidence": 88.0}]},
        {"id": 3, "folder": "keep", "category": "food", "uploaded_at": "2026-12-17",
         "labels": [{"name": "Cake", "confidence": 95.0}, {"name": "Ocean", "confidence": 60.0}]},
    ]


def ids(q):
    return [p["id"] for p in vault._match(_photos(), q)]


def test_korean_word_finds_english_label():
    assert ids("바다") == [1, 2]         # Sea 97%, 해변(Beach) 88%. Ocean 60%인 3번은 확신이 낮아 빠짐
    assert ids("강아지") == [2]
    assert ids("케이크") == [3]


def test_english_and_group_name():
    assert ids("dog") == [2]
    assert ids("음식") == [3]             # 묶음 이름
    assert 1 in ids("풍경")


def test_unknown_word_finds_nothing():
    assert ids("제주도") == []
    assert ids("") == []


def test_match_name_is_korean():
    found = vault._match(_photos(), "sea")
    assert found[0]["match"] == "바다" and found[0]["confidence"] == 97


def test_one_letter_does_not_spread():
    assert "dog" not in search_terms.labels_for("강")   # '강'은 강아지가 아니라 강(River)


def test_two_words_need_both():
    assert ids("바다 노을") == [1]        # 바다와 노을이 둘 다 보이는 사진만
    assert ids("바다 강아지") == [2]      # 해변에 있는 강아지
    assert ids("노을 강아지") == []
    found = vault._match(_photos(), "바다 노을")
    assert found[0]["match"] == "바다 · 노을"


def test_label_shown_in_korean():
    assert search_terms.ko_name("Sunset") == "노을"
    assert search_terms.ko_name("Unknown Thing") == "Unknown Thing"   # 사전에 없으면 영어 그대로


def test_broad_labels_not_in_narrow_words():
    # '하늘'에 Outdoors, '나무'에 Plant처럼 거의 모든 사진에 붙는 라벨은 넣지 않음
    assert "outdoors" not in search_terms.labels_for("하늘")
    assert "plant" not in search_terms.labels_for("나무")
