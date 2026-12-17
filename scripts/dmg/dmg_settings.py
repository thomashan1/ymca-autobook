# dmgbuild settings for the YMCA Booker disk image (scripts/release_mac.sh):
# the app on the left, Applications on the right, an arrow in the background.
# dmgbuild -s dmg_settings.py -D app=<YMCA Booker.app> -D dir=<this folder> "YMCA Booker" out.dmg
import os

app = defines["app"]  # noqa: F821 (set by dmgbuild)
here = defines["dir"]  # noqa: F821
name = os.path.basename(app)

format = "UDZO"
files = [app]
symlinks = {"Applications": "/Applications"}
background = os.path.join(here, "background.png")   # background@2x.png is picked up too
window_rect = ((200, 200), (640, 400))
icon_size = 112
text_size = 13
show_status_bar = show_tab_view = show_toolbar = show_pathbar = show_sidebar = False
default_view = "icon-view"
icon_locations = {name: (160, 175), "Applications": (480, 175)}   # as in make_background.py
