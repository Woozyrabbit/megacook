#!/usr/bin/python3
"""Recipe: tile the windows on a desktop into a neat grid, then verify geometry."""
import sys, time, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'lib'))
import xdo
from rec import chk

VERSION = 3
DESCRIPTION = "Arrange all normal windows on a desktop into a grid and verify with wmctrl"
INPUTS = {"desktop": "1", "cols": "2", "titlebar": "34"}

SCREEN_W, SCREEN_H = 3840, 2160


def run(desktop='1', cols='2', titlebar='34'):
    desk = int(desktop); cols = int(cols)
    wins = [w for w in xdo.list_windows() if w['desk'] == desk and w['w'] > 200 and w['h'] > 200
            and 'nemo-desktop' not in w['title']]
    chk(len(wins) > 0, 'no windows to arrange')
    cols = min(cols, len(wins))
    rows = (len(wins) + cols - 1) // cols
    cw, ch = SCREEN_W // cols, SCREEN_H // rows
    for i, w in enumerate(wins):
        x = (i % cols) * cw
        y = (i // cols) * ch
        # un-maximize first: a maximized window ignores a resize request
        xdo.wm('-i', '-r', w['wid'], '-b', 'remove,maximized_vert,maximized_horz')
        time.sleep(0.2)
        # separate call: combined -e ... -t in one wmctrl invocation lands in the wrong place
        xdo.wm('-i', '-r', w['wid'], '-e', f'0,{x},{y},{cw},{ch - int(titlebar)}')
    time.sleep(0.6)
    after = {w['id']: w for w in xdo.list_windows() if w['desk'] == desk}
    for i, w in enumerate(wins):
        a = after.get(w['id'])
        chk(a is not None, f'window disappeared: {w["title"]}')
        chk(abs(a['w'] - cw) <= 6 and abs(a['h'] - (ch - int(titlebar))) <= 8,
            f'geometry mismatch for {w["title"]}: {a["w"]}x{a["h"]} @ {a["x"]},{a["y"]} want {cw}x{ch - int(titlebar)}')
    return {'tiled': len(wins), 'cols': cols, 'cell': [cw, ch]}
