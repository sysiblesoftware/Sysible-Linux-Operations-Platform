"""Every console that ships the theme setting must ship the control for it.

Reported as "There's no dark mode", against the Visualizer, on a desktop whose
browser prefers light.

The setting has been ONE setting for the whole suite for some time: a script
embedded byte-identically in each console reads one localStorage key, migrates
the three legacy keys, falls back to prefers-color-scheme, and applies the
answer to <html data-theme> before first paint.
tests/test_the_theme_is_one_setting.py pins that script and its behaviour.

What nobody noticed is that three consoles shipped the setting with nothing to
set it with. The comment above the script in each of them says it "exposes
window.sysibleTheme for the toggle to call" -- and in Baseline, Flashback and
the Visualizer, no toggle ever called it. The Controller, SLEP and the IdP each
have one, so to anyone whose desktop was already dark nothing looked wrong.
Follow prefers-color-scheme to light and the console was stuck there.

This checks the RENDERED page, not the source: a toggle that has been moved out
of the header, or a console that grows a second page shell, is the kind of
thing a grep for the constant would sail straight past.
"""
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
CONSOLES = ("baseline", "flashback", "visualizer")


class _Who:
    """Enough of an Identity for the renderers that take one."""

    def __init__(self, user="admin", role="superuser"):
        self.user, self.role = user, role

    @property
    def can_write(self):
        return True


def _console_page(app, ui):
    """The signed-in console page. The refusal pages are deliberately not
    covered: they are a dead end that tells you to go and sign in, and they
    still follow the theme the shared script applied."""
    if app == "baseline":
        return ui.console_page(_Who())
    if app == "flashback":
        return ui.page("admin", "superuser", True)
    return ui.page("admin", "superuser")


@pytest.mark.parametrize("app", CONSOLES)
def test_the_console_offers_a_theme_toggle(app, app_module):
    with app_module(app, "backend.ui") as ui:
        html = _console_page(app, ui)
        assert "class=theme-btn" in html and "id=theme" in html, (
            f"{app} has the theme setting and no way to change it")


@pytest.mark.parametrize("app", CONSOLES)
def test_the_toggle_is_in_the_header_where_the_others_are(app, app_module):
    with app_module(app, "backend.ui") as ui:
        html = _console_page(app, ui)
        head = html[html.index("<header"):html.index("</header>")]
        assert "theme-btn" in head, (
            f"{app}'s toggle is somewhere other than the header")


@pytest.mark.parametrize("app", CONSOLES)
def test_both_icons_ship_so_the_right_one_shows_before_any_script_runs(app, app_module):
    with app_module(app, "backend.ui") as ui:
        html = _console_page(app, ui)
        # In the BUTTON, not anywhere on the page: the stylesheet names both
        # classes too, so `"i-moon" in html` is true of a button that ships
        # only a sun. It passed against exactly that.
        btn = html[html.index("<button class=theme-btn"):]
        btn = btn[:btn.index("</button>") + len("</button>")]
        assert "i-sun" in btn and "i-moon" in btn, f"{app}'s button ships one icon"
        # CSS, not JavaScript, decides which. Writing the icon from script is
        # what wiped the SVGs in an earlier console.
        assert ':root[data-theme="light"] .theme-btn .i-sun{display:none}' in html, (
            f"{app} does not pick its icon off <html data-theme>")


@pytest.mark.parametrize("app", CONSOLES)
def test_the_toggle_goes_through_the_one_shared_setting(app, app_module):
    """Not localStorage directly. Three consoles writing three keys is the
    fault the shared script exists to have fixed."""
    with app_module(app, "backend.ui") as ui:
        html = _console_page(app, ui)
        assert "window.sysibleTheme.set(" in html, (
            f"{app}'s toggle does not call the shared setter")
        wiring = html[html.index("getElementById('theme')"):]
        wiring = wiring[:wiring.index("</script>")]
        assert "localStorage" not in wiring, (
            f"{app}'s toggle writes storage itself instead of going through "
            "window.sysibleTheme.set")


def test_the_three_copies_have_not_drifted():
    """Duplicated deliberately -- three services, three images, no shared
    bundle -- so the only thing that can keep them honest is this."""
    seen = {}
    for app in CONSOLES:
        text = (REPO / app / "backend" / "ui.py").read_text()
        for name in ("_THEME_BTN", "_THEME_BTN_JS"):
            m = re.search(r"^%s = \(\n(.*?)^\)$" % name, text, re.S | re.M)
            assert m, f"{app} has no {name}"
            seen.setdefault(name, {})[app] = m.group(1)
    for name, copies in seen.items():
        first = CONSOLES[0]
        for app in CONSOLES[1:]:
            assert copies[app] == copies[first], (
                f"{app}'s {name} has drifted from {first}'s")


@pytest.mark.parametrize("app", CONSOLES)
def test_the_toggle_does_not_need_a_signed_in_writer(app, app_module):
    """Looking closer is not an edit. A read-only viewer gets the toggle too."""
    with app_module(app, "backend.ui") as ui:
        if app == "baseline":
            who = _Who()
            type(who).can_write = property(lambda self: False)
            html = ui.console_page(who)
            type(who).can_write = property(lambda self: True)
        elif app == "flashback":
            html = ui.page("reader", "auditor", False)
        else:
            html = ui.page("reader", "auditor")
        assert "class=theme-btn" in html, f"{app} hides the toggle from a reader"
