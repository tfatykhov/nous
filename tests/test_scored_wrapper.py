"""Tests for _ScoredWrapper."""

from nous.heart.search import _ScoredWrapper, _wrap_with_score


class FakeItem:
    """Minimal item with a score."""
    def __init__(self, score, name="item"):
        self.score = score
        self.name = name
        self.id = name


class TestScoredWrapper:
    def test_score_override(self):
        item = FakeItem(score=0.5)
        wrapped = _ScoredWrapper(item, 0.8)
        assert wrapped.score == 0.8

    def test_delegates_other_attrs(self):
        item = FakeItem(score=0.5, name="test")
        wrapped = _ScoredWrapper(item, 0.8)
        assert wrapped.name == "test"
        assert wrapped.id == "test"

    def test_original_unchanged(self):
        item = FakeItem(score=0.5)
        _ScoredWrapper(item, 0.8)
        assert item.score == 0.5

    def test_wrap_with_score(self):
        item = FakeItem(score=0.5)
        wrapped = _wrap_with_score(item, 0.65)
        assert wrapped.score == 0.65

