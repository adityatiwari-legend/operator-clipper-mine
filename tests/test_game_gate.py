"""A game_only pack (gta6) is never used for a stream that reports another game; other packs keep their setting."""
import pytest

from clipper import niches as N


@pytest.mark.parametrize("game,title,source,explicit,want", [
    ("World of Warcraft", "", None, None, "gaming"),
    ("Grand Theft Auto VI", "", None, None, "gta6"),
    ("World of Warcraft", "", "gta6", None, "gaming"),
    ("World of Warcraft", "", None, "gta6", "gta6"),       # an explicit job choice is honored
    ("Just Chatting", "", "events", None, "events"),      # not game_only: the source setting stays
])
def test_resolve_game_gate(cfg, game, title, source, explicit, want):
    cfg.niche.default = "gta6"
    assert N.resolve(cfg, explicit, game, title, source=source) == want
