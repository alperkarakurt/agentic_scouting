"""Tests for the percentile radar chart."""

import numpy as np
import pytest

from src.radar import label_alignment, radar_chart
from src.similarity import find_player


def test_radar_writes_a_png_named_after_the_player_and_team(db, tmp_path):
    path = radar_chart(db, 3961, 22, out_dir=tmp_path)  # N'Golo Kanté, Leicester City
    assert path == tmp_path / "3961_22.png"
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert path.stat().st_size > 20_000  # a drawn chart, not an empty canvas


def test_no_radar_for_goalkeepers(db, tmp_path):
    with pytest.raises(ValueError, match="goalkeepers"):
        radar_chart(db, *find_player(db, "Kasper Schmeichel"), out_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_no_radar_for_a_player_not_in_player_stats(db, tmp_path):
    with pytest.raises(ValueError, match="not in player_stats"):
        radar_chart(db, -1, -1, out_dir=tmp_path)


def test_labels_on_the_right_start_at_their_spoke_and_on_the_left_end_at_it():
    # Angles run clockwise from the top.
    assert label_alignment(0) == "center"
    assert label_alignment(np.pi / 2) == "left"
    assert label_alignment(np.pi) == "center"
    assert label_alignment(3 * np.pi / 2) == "right"
