"""Midnight Plum palette for the terminal UI; readers and runners do not import it."""

from textual.theme import Theme

COLOR_BACKGROUND = "#100F18"
COLOR_SURFACE = "#171424"
COLOR_PANEL = "#201A30"
COLOR_SELECTION = "#2D2247"
COLOR_DIVIDER = "#3D3551"
COLOR_TEXT = "#EEEAF6"
COLOR_MUTED = "#A8A0B9"
COLOR_DIM = "#938AA4"
COLOR_FOCUS = "#C5A9FF"
COLOR_SUCCESS = "#83DAB8"
COLOR_WARNING = "#F1C781"
COLOR_ERROR = "#FF9BA7"
COLOR_INFO = "#8ACDEB"

MIDNIGHT_PLUM = Theme(
    name="midnight-plum",
    primary=COLOR_FOCUS,
    secondary=COLOR_INFO,
    accent=COLOR_FOCUS,
    foreground=COLOR_TEXT,
    background=COLOR_BACKGROUND,
    surface=COLOR_SURFACE,
    panel=COLOR_PANEL,
    warning=COLOR_WARNING,
    error=COLOR_ERROR,
    success=COLOR_SUCCESS,
    text_alpha=1,
    variables={
        "plum-muted": COLOR_MUTED,
        "plum-dim": COLOR_DIM,
        "plum-divider": COLOR_DIVIDER,
        "plum-selection": COLOR_SELECTION,
        "plum-info": COLOR_INFO,
    },
)
