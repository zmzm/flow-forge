"""Midnight Plum palette for the terminal UI; readers and runners do not import it."""

from dataclasses import replace

from textual.theme import Theme

COLOR_BACKGROUND = "#100F18"
COLOR_SURFACE = "#171424"
COLOR_PANEL = "#201A30"
COLOR_SELECTION = "#352B49"
COLOR_DIVIDER = "#3D3551"
COLOR_TEXT = "#EEEAF6"
COLOR_MUTED = "#C0B7D0"
COLOR_DIM = "#ACA2BF"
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
        "footer-description-foreground": COLOR_MUTED,
        "footer-key-foreground": COLOR_FOCUS,
        "block-cursor-background": COLOR_SELECTION,
        "block-cursor-foreground": COLOR_TEXT,
        "block-cursor-blurred-background": COLOR_SELECTION,
        "block-cursor-blurred-text-style": "bold",
    },
)


# Rich's 256-color conversion of near-black plum can jump to palette index 17
# (navy), which can be high-saturation blue in the user's terminal palette.
# Neutral RGB grays at the xterm ramp values reliably downconvert to 232–255.
def _neutral(name: str, *, limited: bool) -> Theme:
    background, surface, panel, selected = (
        ("#000000", "#000000", "#000000", "#000000")
        if limited
        else ("#121212", "#1C1C1C", "#262626", "#3A3A3A")
    )
    text, muted, focus = (
        ("#FFFFFF", "#C0C0C0", "#FFFFFF") if limited else ("#EEEEEE", "#BCBCBC", "#DADADA")
    )
    return replace(
        MIDNIGHT_PLUM,
        name=name,
        primary=focus,
        secondary=muted,
        accent=focus,
        foreground=text,
        background=background,
        surface=surface,
        panel=panel,
        variables={
            **MIDNIGHT_PLUM.variables,
            "plum-muted": muted,
            "plum-dim": muted,
            "plum-divider": "#808080" if limited else "#585858",
            "plum-selection": selected,
            "plum-info": muted,
            "block-cursor-background": selected,
            "block-cursor-foreground": text,
            "block-cursor-blurred-background": selected,
            "footer-description-foreground": muted,
            "footer-key-foreground": focus,
        },
    )


PLUM_256 = _neutral("midnight-plum-256", limited=False)
PLUM_LOW_COLOR = _neutral("midnight-plum-low-color", limited=True)


def theme_for_terminal(color_system: str | None, *, no_color: bool = False) -> Theme:
    if no_color:
        return PLUM_LOW_COLOR
    if color_system == "truecolor":
        return MIDNIGHT_PLUM
    if color_system == "256":
        return PLUM_256
    return PLUM_LOW_COLOR
