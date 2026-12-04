"""Similarity tests: similar players by cosine similarity on z-scores."""

import numpy as np
import pytest
from sklearn.metrics.pairwise import cosine_similarity

from src.metrics import METRICS
from src.similarity import find_player, group_profiles, similar_players

KANTE = (3961, 22)  # N'Golo Kanté, Leicester City


def test_z_scores_have_mean_0_and_sd_1_within_the_group(db):
    _, z = group_profiles(db, "CM")
    assert z.shape[1] == len(METRICS)
    assert np.allclose(z.mean(axis=0), 0)
    assert np.allclose(z.std(axis=0), 1)


def test_similarity_to_yourself_is_1_and_the_matrix_is_symmetric(db):
    _, z = group_profiles(db, "CM")
    sim = cosine_similarity(z)
    assert np.allclose(np.diag(sim), 1)
    assert np.allclose(sim, sim.T)


def test_kante_and_the_closest_match_score_each_other_the_same(db):
    best = similar_players(db, *KANTE, n=1).iloc[0]
    # From the other side: every CM, so Kanté is surely in the list.
    back = similar_players(db, best.player_id, best.team_id, n=1000)
    kante = back[back.player_id == KANTE[0]].iloc[0]
    assert kante.similarity == pytest.approx(best.similarity)


def test_results_stay_in_the_group_are_sorted_and_leave_the_player_out(db):
    result = similar_players(db, *KANTE, n=10)
    assert len(result) == 10
    assert set(result.position_group) == {"CM"}
    assert KANTE[0] not in set(result.player_id)
    assert list(result.similarity) == sorted(result.similarity, reverse=True)
    assert result.similarity.between(-1, 1).all()


def test_a_player_with_two_clubs_is_never_their_own_match(db):
    # Jonjo Shelvey played for Newcastle and Swansea: both rows are the same player.
    shelvey = db.execute("SELECT player_id, team_id FROM player_stats WHERE player_name = 'Jonjo Shelvey'").fetchall()
    assert len(shelvey) == 2
    result = similar_players(db, *shelvey[0], n=1000)
    assert shelvey[0][0] not in set(result.player_id)


def test_goalkeepers_are_not_compared(db):
    with pytest.raises(ValueError, match="goalkeepers"):
        similar_players(db, *find_player(db, "Kasper Schmeichel"))


def test_find_player(db):
    assert find_player(db, "N'Golo Kanté") == KANTE
    assert find_player(db, "n'golo kanté") == KANTE  # case does not matter
    with pytest.raises(ValueError, match="no player"):
        find_player(db, "Not A Player")
    # Two different players share the display name "Danilo": never guess.
    with pytest.raises(ValueError, match="2 seasons"):
        find_player(db, "Danilo")
