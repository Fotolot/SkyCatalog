"""Pozycja i kierunek lotu drona w danej chwili filmu – na podstawie próbek z pliku SRT.

Próbki zapisane w katalogu (``Catalog.track_samples``) mają postać ``[t, lat, lon, alt]``, gdzie
``t`` to sekunda nagrania (początek napisu SRT), a ``lat``/``lon`` to pozycja DRONA (bez GPS: None).

Kierunek to kurs nad ziemią (kierunek przemieszczania), liczony z położenia nieco przed i nieco po
danej chwili. Gdy dron wisi w miejscu, zachowywany jest ostatni wiarygodny kierunek. W luce GPS
(brak próbek dłużej niż ``GAP_S``) pozycja jest nieznana – strzałka jest wtedy ukrywana.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass

GAP_S = 2.0            # dłuższa przerwa między próbkami = luka (bez pozycji)
HEADING_WINDOW_S = 1.0  # okno do wyznaczenia kierunku (± od bieżącej chwili)
MIN_MOVE_M = 0.8        # mniejsze przemieszczenie w oknie = zawis (kierunek bez zmian)


@dataclass(frozen=True)
class FlightPosition:
    lat: float
    lon: float
    heading: float | None      # stopnie od północy, zgodnie z ruchem wskazówek zegara
    speed_ms: float | None
    alt: float | None


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(min(1.0, a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


class FlightTimeline:
    def __init__(self, samples: list | None) -> None:
        pts = []
        for s in samples or []:
            try:
                t, lat, lon = float(s[0]), s[1], s[2]
            except (TypeError, ValueError, IndexError):
                continue
            if lat is None or lon is None:
                continue
            alt = s[3] if len(s) > 3 else None
            pts.append((t, float(lat), float(lon), alt))
        pts.sort(key=lambda p: p[0])
        self.points = pts
        self.times = [p[0] for p in pts]

    def __bool__(self) -> bool:
        return len(self.points) >= 1

    def _interp(self, t: float) -> tuple[float, float, float | None] | None:
        """Pozycja w chwili t (interpolacja liniowa) albo None w luce / poza nagraniem."""
        pts, times = self.points, self.times
        if not pts or t < times[0] - GAP_S / 2 or t > times[-1] + GAP_S / 2:
            return None
        i = bisect.bisect_right(times, t)
        if i == 0:
            return pts[0][1], pts[0][2], pts[0][3]
        if i == len(pts):
            return pts[-1][1], pts[-1][2], pts[-1][3]
        a, b = pts[i - 1], pts[i]
        if b[0] - a[0] > GAP_S:
            return None
        k = 0.0 if b[0] == a[0] else (t - a[0]) / (b[0] - a[0])
        alt = None if a[3] is None or b[3] is None else a[3] + (b[3] - a[3]) * k
        return a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k, alt

    def _heading(self, t: float) -> tuple[float | None, float | None]:
        """(kurs, prędkość) z przemieszczenia w oknie wokół t; przy zawisie – ostatni kurs w ruchu."""
        step = HEADING_WINDOW_S
        back = t
        while back >= (self.times[0] if self.times else 0) - step:
            p0 = self._interp(back - step)
            p1 = self._interp(back + step)
            if p0 is None or p1 is None:
                return None, None
            d = _distance_m(p0[0], p0[1], p1[0], p1[1])
            if d >= MIN_MOVE_M:
                speed = d / (2 * step) if back == t else 0.0
                return bearing_deg(p0[0], p0[1], p1[0], p1[1]), speed
            back -= step                    # zawis – szukaj ostatniego ruchu wstecz
            if t - back > 60:
                break
        return None, 0.0

    def at(self, t: float) -> FlightPosition | None:
        pos = self._interp(t)
        if pos is None:
            return None
        heading, speed = self._heading(t)
        return FlightPosition(pos[0], pos[1], heading, speed, pos[2])
