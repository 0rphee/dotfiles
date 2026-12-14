import time
from datetime import datetime

from kitty.boss import get_boss
from kitty.fast_data_types import Screen, add_timer, get_options
from kitty.tab_bar import (
    DrawData,
    ExtraData,
    Formatter,
    TabBarData,
    as_rgb,
    draw_attributed_string,
    draw_title,
)
from kitty.utils import color_as_int

SEPARATOR_SYMBOL, SOFT_SEPARATOR_SYMBOL = ("", "")
ICON = "  "
SLIDE_SECONDS = 0.18  # active-tab highlight slide duration
FRAME_SECONDS = 0.016  # ~60 fps redraw while sliding
CLOCK_SECONDS = 60.0  # date refresh

# Per-draw state. A draw pass runs start to end, so module globals are safe.
_tabs: list = []  # (start, end, fg, hard_separator, is_active, tab_id) of the tab being drawn
_anim: dict = {}  # id(screen) -> {tab_id, src, dst, t0}
_frame_timer = False
_clock_started = False
_slide_ok = True  # ponytail: set False if the cell API fails, bar then switches instantly


def _rgb(c) -> int:
    return as_rgb(color_as_int(c))


def _redraw(_=None):
    # update_tab_bar_data re-runs draw_tab; mark_tab_bar_dirty uploads the result
    for tm in get_boss().all_tab_managers:
        tm.update_tab_bar_data()
        tm.mark_tab_bar_dirty()


def _frame(_=None):
    global _frame_timer
    _frame_timer = False
    _redraw()


def _draw_icon(screen: Screen, index: int) -> int:
    if index != 1:
        return 0
    opts = get_options()
    fg, bg = screen.cursor.fg, screen.cursor.bg
    screen.cursor.fg = _rgb(opts.background)
    screen.cursor.bg = _rgb(opts.color6)
    screen.draw(ICON)
    screen.cursor.fg, screen.cursor.bg = fg, bg
    return screen.cursor.x


def _draw_left_status(
    draw_data: DrawData,
    screen: Screen,
    tab: TabBarData,
    max_title_length: int,
    index: int,
    extra_data: ExtraData,
) -> tuple[int, bool]:
    """Draw one tab. Returns (end x, ends with a hard separator)."""
    tab_bg = screen.cursor.bg
    default_bg = as_rgb(int(draw_data.default_bg))
    if extra_data.next_tab:
        next_tab_bg = as_rgb(draw_data.tab_bg(extra_data.next_tab))
        soft = next_tab_bg == tab_bg
    else:
        next_tab_bg = default_bg
        soft = False
    screen.draw(" ")
    screen.cursor.bg = tab_bg
    draw_title(draw_data, screen, tab, index, max_title_length)
    if soft:
        screen.draw(" " + SOFT_SEPARATOR_SYMBOL)
    else:
        screen.draw(" ")
        screen.cursor.fg = tab_bg
        screen.cursor.bg = next_tab_bg
        screen.draw(SEPARATOR_SYMBOL)
    return screen.cursor.x, not soft


def _draw_right_status(screen: Screen, status: str) -> None:
    opts = get_options()
    draw_attributed_string(Formatter.reset, screen)
    screen.cursor.x = screen.columns - len(status)
    screen.cursor.fg = _rgb(opts.background)
    screen.cursor.bg = _rgb(opts.color1)
    screen.draw(status)
    screen.cursor.bg = 0


def _bounds(a: dict, now: float) -> tuple[float, float]:
    # ease-out cubic: fast start, soft landing
    k = 1 - (1 - min(1.0, max(0.0, (now - a["t0"]) / SLIDE_SECONDS))) ** 3
    return tuple(s + (d - s) * k for s, d in zip(a["src"], a["dst"]))


def _recolor(screen: Screen, draw_data: DrawData, ws: float, we: float) -> None:
    """Repaint tab cells so the active colour covers cells [ws, we)."""
    line = screen.line(0)
    abg, ibg = _rgb(draw_data.active_bg), _rgb(draw_data.inactive_bg)
    afg, ifg = _rgb(draw_data.active_fg), _rgb(draw_data.inactive_fg)
    dbg = _rgb(draw_data.default_bg)
    last_end = _tabs[-1][1]

    def inside(x):
        return ws <= x < we

    def bg(x):
        return dbg if x >= last_end else (abg if inside(x) else ibg)

    def paint(x, fg=None, bgc=None, only_fg=None):
        c = line.cursor_from(x)
        if bgc is not None:
            c.bg = bgc
        if fg is not None:
            c.fg = fg
        elif only_fg is not None and c.fg == only_fg:
            c.fg = afg if inside(x) else ifg
        line.apply_cursor(c, x, 1)

    for start, end, tab_fg, hard, _active, _id in _tabs:
        for x in range(start, end - 1):
            paint(x, bgc=bg(x), only_fg=tab_fg)
        x = end - 1
        if hard:  # powerline triangle: left colour as fg, right colour as bg
            paint(x, fg=bg(x - 1), bgc=bg(x + 1))
        else:
            paint(x, bgc=bg(x))


def _animate(screen: Screen, draw_data: DrawData) -> None:
    global _frame_timer, _slide_ok
    active = next((t for t in _tabs if t[4]), None)
    if active is None or not _slide_ok:
        return
    dst = (active[0], active[1] - 1)
    now = time.monotonic()
    a = _anim.get(id(screen))
    if a is None:
        a = _anim[id(screen)] = {"tab_id": active[5], "src": dst, "dst": dst, "t0": -SLIDE_SECONDS}
    elif a["tab_id"] != active[5]:
        a.update(tab_id=active[5], src=_bounds(a, now), dst=dst, t0=now)
    elif now - a["t0"] >= SLIDE_SECONDS:
        a.update(src=dst, dst=dst)  # settled: follow resizes and retitles instantly
    else:
        a["dst"] = dst
    if now - a["t0"] >= SLIDE_SECONDS:
        return
    ws, we = (round(v) for v in _bounds(a, now))
    try:
        _recolor(screen, draw_data, ws, we)
    except Exception:
        _slide_ok = False
        return
    if not _frame_timer:
        _frame_timer = True
        add_timer(_frame, FRAME_SECONDS, False)


def draw_tab(
    draw_data: DrawData,
    screen: Screen,
    tab: TabBarData,
    before: int,
    max_title_length: int,
    index: int,
    is_last: bool,
    extra_data: ExtraData,
) -> int:
    global _clock_started
    if not _clock_started:
        _clock_started = True
        add_timer(_redraw, CLOCK_SECONDS, True)
    # kitty first runs a layout pass (for_layout) to measure tabs; keep it side-effect free
    drawing = not extra_data.for_layout
    status = datetime.now().strftime(" %d.%m.%Y ")
    tab_fg = screen.cursor.fg
    if is_last:
        max_title_length = max(1, max_title_length - len(status))
    icon_end = _draw_icon(screen, index)
    if screen.cursor.x >= screen.columns - len(status):
        return screen.cursor.x
    end, hard = _draw_left_status(draw_data, screen, tab, max_title_length, index, extra_data)
    if drawing:
        if index == 1:
            _tabs.clear()
        _tabs.append((max(before, icon_end), end, tab_fg, hard, tab.is_active, tab.tab_id))
        if is_last:
            _animate(screen, draw_data)
            _draw_right_status(screen, status)
    return end
