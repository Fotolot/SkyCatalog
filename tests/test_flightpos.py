"""Pozycja i kierunek drona w chwili filmu (z próbek SRT)."""
import unittest

from sortowanie.flightpos import FlightTimeline, bearing_deg

LAT, LON = 50.0, 22.0
DLAT = 0.00001          # ok. 1,1 m na północ
DLON = 0.0000155        # ok. 1,1 m na wschód przy 50° N


def line(n, dlat, dlon, t0=0.0, step=0.1, start=(LAT, LON)):
    return [[t0 + i * step, start[0] + i * dlat, start[1] + i * dlon, 30.0] for i in range(n)]


class FlightTimelineTests(unittest.TestCase):
    def test_bearing(self):
        self.assertAlmostEqual(bearing_deg(LAT, LON, LAT + 0.01, LON), 0.0, places=3)
        self.assertAlmostEqual(bearing_deg(LAT, LON, LAT, LON + 0.01), 90.0, delta=0.1)
        self.assertAlmostEqual(bearing_deg(LAT, LON, LAT - 0.01, LON), 180.0, places=3)
        self.assertAlmostEqual(bearing_deg(LAT, LON, LAT, LON - 0.01), 270.0, delta=0.1)

    def test_heading_north_then_east(self):
        north = line(100, DLAT, 0)                       # 10 s na północ
        last = north[-1]
        east = line(100, 0, DLON, t0=10.0, start=(last[1], last[2]))
        tl = FlightTimeline(north + east)
        p = tl.at(5.0)
        self.assertAlmostEqual(p.heading, 0.0, delta=2)
        self.assertAlmostEqual(p.speed_ms, 11.1, delta=1.0)  # ~1,1 m co 0,1 s
        self.assertAlmostEqual(tl.at(15.0).heading, 90.0, delta=2)

    def test_position_follows_video_time(self):
        tl = FlightTimeline(line(100, DLAT, 0))
        p = tl.at(2.55)                                  # między próbkami – interpolacja
        self.assertAlmostEqual(p.lat, LAT + 25.5 * DLAT, places=7)
        self.assertEqual(p.lon, LON)

    def test_hover_keeps_last_heading(self):
        moving = line(50, 0, DLON)                       # 5 s na wschód
        last = moving[-1]
        hover = [[5.0 + i * 0.1, last[1], last[2], 30.0] for i in range(1, 60)]
        tl = FlightTimeline(moving + hover)
        p = tl.at(9.0)
        self.assertAlmostEqual(p.heading, 90.0, delta=2)
        self.assertEqual(p.speed_ms, 0.0)

    def test_gps_gap_hides_position(self):
        a = line(30, DLAT, 0)                            # 0–2,9 s
        b = line(30, DLAT, 0, t0=10.0)                   # 10–12,9 s (luka 7 s)
        tl = FlightTimeline(a + b)
        self.assertIsNone(tl.at(6.0))
        self.assertIsNotNone(tl.at(11.0))
        self.assertIsNone(tl.at(30.0))                   # po końcu nagrania

    def test_samples_without_gps_and_bad_data_ignored(self):
        samples = line(20, DLAT, 0) + [[2.0, None, None, None], ["x", 1, 2], [3.0]]
        tl = FlightTimeline(samples)
        self.assertEqual(len(tl.points), 20)
        self.assertFalse(FlightTimeline(None))
        self.assertIsNone(FlightTimeline([]).at(1.0))


if __name__ == "__main__":
    unittest.main()
