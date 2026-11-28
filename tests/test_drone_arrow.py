"""Strzałka drona na mapie: pozycja z SRT w chwili filmu, przełącznik wł./wył., ukrywanie."""
import os
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from sortowanie.ui.map_tab import MapTab
except ImportError:  # pragma: no cover
    MapTab = None

from sortowanie.config import DEFAULT_SETTINGS

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = [[i * 0.1, 50.0, 22.0 + i * 0.0000155, 30.0] for i in range(100)]   # 10 s na wschód


class FakeCatalog:
    def __init__(self):
        self.calls = 0

    def track_samples(self, mid):
        self.calls += 1
        return SAMPLES if mid == 7 else None


class FakeSettings(dict):
    def set(self, k, v):
        self[k] = v

    def save(self):
        self["saved"] = True


def fake_tab(checked=True):
    sent = []
    tab = SimpleNamespace(
        catalog=FakeCatalog(), settings=FakeSettings(), _timelines={}, _drone_shown=False,
        _last_playback=(-1, -1.0), map=SimpleNamespace(send=lambda t, **kw: sent.append((t, kw))),
        cb_drone=SimpleNamespace(isChecked=lambda: checked))
    tab._timeline = lambda mid: MapTab._timeline(tab, mid)
    tab._on_playback = lambda mid, s: MapTab._on_playback(tab, mid, s)
    return tab, sent


@unittest.skipIf(MapTab is None, "PySide6 niedostępny")
class DroneArrowTests(unittest.TestCase):
    def test_position_and_heading_follow_video(self):
        tab, sent = fake_tab()
        tab._on_playback(7, 5.0)
        kind, kw = sent[-1]
        self.assertEqual(kind, "drone")
        self.assertAlmostEqual(kw["position"]["heading"], 90.0, delta=2)
        self.assertAlmostEqual(kw["position"]["lon"], 22.0 + 50 * 0.0000155, places=6)
        tab._on_playback(7, 6.0)
        self.assertEqual(tab.catalog.calls, 1)              # próbki wczytane raz na film

    def test_hidden_when_stopped_or_unknown(self):
        tab, sent = fake_tab()
        tab._on_playback(7, 5.0)
        tab._on_playback(-1, -1.0)                          # stop / inny materiał
        self.assertEqual(sent[-1], ("drone", {"position": None}))
        n = len(sent)
        tab._on_playback(-1, -1.0)
        self.assertEqual(len(sent), n)                      # bez powtórzeń
        tab._on_playback(8, 1.0)                            # film bez SRT
        tab._on_playback(7, 50.0)                           # poza nagraniem
        self.assertEqual(len(sent), n)

    def test_toggle_off_hides_and_is_saved(self):
        tab, sent = fake_tab(checked=False)
        tab._drone_shown = True
        tab._last_playback = (7, 5.0)
        MapTab._on_drone_toggled(tab, False)
        self.assertEqual(sent[-1], ("drone", {"position": None}))
        self.assertIs(tab.settings["map_drone_arrow"], False)
        self.assertTrue(tab.settings["saved"])

    def test_default_on(self):
        self.assertIs(DEFAULT_SETTINGS["map_drone_arrow"], True)

    def test_map_script_handles_drone_safely(self):
        js = (ROOT / "sortowanie" / "web" / "map.js").read_text(encoding="utf-8")
        self.assertIn("case 'drone'", js)
        self.assertIn("createElementNS", js)
        self.assertNotIn(".innerHTML =", js)


if __name__ == "__main__":
    unittest.main()
