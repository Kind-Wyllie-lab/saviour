"""draw_boxed_text: one text over a darkened box, nothing drawn outside it."""

import numpy as np

from src.modules.overlay_text import draw_boxed_text


def test_box_darkens_and_text_drawn():
    frame = np.full((60, 330, 3), 120, np.uint8)
    draw_boxed_text(frame, "DROPPED 4 FRAMES (last 10s)", (10, 35), 0.55, (60, 60, 255))
    assert frame[33, 8].tolist() == [40, 40, 40]          # inside the box, no glyph
    assert (frame[20:40, 10:250, 2] > 200).any()          # red text drawn
    assert frame[5, 5].tolist() == [120, 120, 120]        # outside the box untouched
    assert frame[50, 300].tolist() == [120, 120, 120]


def test_clipped_at_frame_edge():
    frame = np.full((20, 40, 3), 90, np.uint8)
    draw_boxed_text(frame, "A LONG WARNING", (2, 10), 0.55, (255, 255, 255))
    assert frame.shape == (20, 40, 3)
