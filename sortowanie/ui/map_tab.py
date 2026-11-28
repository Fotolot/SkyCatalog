"""Zakładka „Mapa materiałów”: skanowanie komputera, filtry, mapa Leaflet i podgląd.

Zakładka tylko ODCZYTUJE materiały – nie zmienia metadanych, nazw ani położenia plików.
Lokalizacje pochodzą z lokalnego katalogu (EXIF / SRT). Overpass nie jest tu używany.
"""

from __future__ import annotations

import math
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLineEdit,
                               QMessageBox, QProgressBar, QPushButton, QSplitter, QTabWidget, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import catalog as cat
from ..config import Settings
from ..flightpos import FlightTimeline
from ..mapgeom import thin_latlon
from ..refresh import LibraryRefresher, RefreshProgress
from ..scanner import Scanner
from ..tiles import provider_from_settings
from .common import DateField, Poster, flow, materials_word, plain_label, scrollable, shrinkable, splitter
from .dialogs import ScanSettingsDialog, SkipsDialog
from .place_list import PlaceList
from .preview_panel import PreviewPanel
from .webmap import MapWidget

MAX_POINTS_IN_VIEW = 20000      # powyżej – przerzedzanie rysowania (wybór kliknięciem widzi wszystkie)
MAX_TRACKS_PER_MESSAGE = 400
LIST_LIMIT = 2000
CATEGORIES = [("Wszystkie kategorie", None), ("Hobby", "hobby"), ("Eventy", "eventy"),
              ("Zlecenia", "zlecenia"), ("Nieprzypisane", cat.UNASSIGNED)]


def meters_per_px(lat: float, zoom: int) -> float:
    return 156543.03392 * math.cos(math.radians(lat)) / (2 ** zoom)


class MapTab(QWidget):
    scanFinished = Signal()

    def __init__(self, catalog: cat.Catalog, settings: Settings, dark: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.catalog = catalog
        self.settings = settings
        self.dark = dark
        self.scanner: Scanner | None = None
        self.refresher: LibraryRefresher | None = None
        self.view: dict | None = None
        self.selected_id: int | None = None
        self._poster = Poster(self)
        self._poster.event.connect(self._on_scan_event)
        self._filter_timer = QTimer(self, singleShot=True, interval=250, timeout=self._apply_filters)
        self._last_run = 0
        self._build()
        self._had_located = self.catalog.bounds(cat.Filters()) is not None
        self._load_filter_values()
        self._refresh_lists()
        self._update_scan_buttons()

    # ══ Budowa ═════════════════════════════════════════════════
    def _build(self) -> None:
        # Skanowanie
        scan_box = QGroupBox("Skanowanie komputera", self)
        self.btn_scan = QPushButton("Skanuj komputer")
        self.btn_cancel = QPushButton("Anuluj")
        self.btn_resume = QPushButton("Wznów")
        self.btn_scan_settings = QPushButton("Ustawienia skanowania…")
        self.btn_scan.clicked.connect(self.start_scan)
        self.btn_refresh = QPushButton("Odśwież bibliotekę")
        self.btn_refresh.setToolTip("Sprawdza ponownie foldery z zaindeksowanymi materiałami (bez skanowania "
                                    "całego komputera): usuwa wpisy plików, których już nie ma, dodaje nowe "
                                    "i odczytuje zmienione. Pliki na dysku nie są zmieniane.")
        self.btn_refresh.clicked.connect(self.refresh_library)
        self.btn_cancel.clicked.connect(self.cancel_scan)
        self.btn_resume.clicked.connect(lambda: self.start_scan(resume=True))
        self.btn_scan_settings.clicked.connect(self._scan_settings)
        self.scan_progress = QProgressBar()
        self.scan_progress.setTextVisible(False)
        self.scan_status = plain_label("", wrap=True)
        self.scan_folder = plain_label("", hint=True)
        self.scan_folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.btn_skips = QPushButton("Pominięte…")
        self.btn_skips.clicked.connect(self._show_skips)
        g = QVBoxLayout(scan_box)
        g.addWidget(flow(self.btn_scan, self.btn_refresh, self.btn_cancel, self.btn_resume, self.btn_scan_settings,
                         self.btn_skips))
        g.addWidget(self.scan_progress)
        g.addWidget(self.scan_status)
        g.addWidget(self.scan_folder)

        # Filtry
        flt = QGroupBox("Filtry", self)
        self.cb_photos = QCheckBox("Pokaż zdjęcia")
        self.cb_videos = QCheckBox("Pokaż wideo")
        self.cb_photos.setChecked(True)
        self.cb_videos.setChecked(True)
        self.date_from = DateField(placeholder="od RRRR-MM-DD")
        self.date_to = DateField(placeholder="do RRRR-MM-DD")
        self.category = QComboBox()
        for label, key in CATEGORIES:
            self.category.addItem(label, key)
        self.town = QComboBox()
        self.event = QComboBox()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Nazwa lub fragment ścieżki…")
        self.search.setClearButtonEnabled(True)
        self.btn_clear = QPushButton("Wyczyść filtry")
        self.btn_clear.clicked.connect(self.clear_filters)
        for w in (self.cb_photos, self.cb_videos):
            w.toggled.connect(self._on_layers)
        for w in (self.date_from, self.date_to):
            w.changed.connect(lambda _t: self._filter_timer.start())
        for w in (self.category, self.town, self.event):
            w.currentIndexChanged.connect(lambda _i: self._filter_timer.start())
        self.search.textChanged.connect(lambda _t: self._filter_timer.start())
        f = QFormLayout(flt)
        f.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        kinds = QHBoxLayout()
        kinds.addWidget(self.cb_photos)
        kinds.addWidget(self.cb_videos)
        f.addRow(kinds)
        f.addRow("Data wykonania od:", self.date_from)
        f.addRow("do:", self.date_to)
        f.addRow("Kategoria:", self.category)
        f.addRow("Miejscowość:", self.town)
        f.addRow("Wydarzenie / zlecenie:", self.event)
        f.addRow("Szukaj:", self.search)
        f.addRow(self.btn_clear)

        # Listy
        self.lists = QTabWidget(self)
        self.lists.setUsesScrollButtons(True)
        self.lists.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.lists.setMinimumWidth(120)
        self.list_located = self._make_list()
        self.list_missing = self._make_list()
        self.lists.addTab(self.list_located, "Na mapie")
        self.lists.addTab(self.list_missing, "Bez lokalizacji")
        self.list_info = plain_label("", hint=True, wrap=True)

        lists_box = QWidget(self)
        lb = QVBoxLayout(lists_box)
        lb.setContentsMargins(0, 0, 0, 0)
        lb.addWidget(self.lists, 1)
        lb.addWidget(self.list_info)
        left = splitter(Qt.Orientation.Vertical, "map_left", scrollable(scan_box), scrollable(flt), lists_box,
                        sizes=[170, 300, 400], stretch=[0, 0, 1])

        # Mapa
        center = QWidget(self)
        cl = QVBoxLayout(center)
        cl.setContentsMargins(0, 0, 0, 0)
        self.btn_all = QPushButton("Pokaż wszystkie materiały")
        self.btn_all.clicked.connect(self.fit_all)
        self.btn_fit_sel = QPushButton("Przybliż do wybranego")
        self.btn_fit_sel.clicked.connect(lambda: self.selected_id and self.select(self.selected_id, fit=True))
        self.map_status = shrinkable(plain_label("", hint=True))
        self.cb_drone = QCheckBox("Strzałka kierunku lotu (SRT)")
        self.cb_drone.setToolTip("Podczas odtwarzania filmu pokazuje na mapie, gdzie jest dron i w którą "
                                 "stronę się przemieszcza – według pliku SRT zsynchronizowanego z filmem.")
        self.cb_drone.setChecked(bool(self.settings.get("map_drone_arrow")))
        self.cb_drone.toggled.connect(self._on_drone_toggled)
        self._timelines: dict[int, FlightTimeline] = {}
        self._drone_shown = False
        self._last_playback = (-1, -1.0)
        cl.addWidget(flow(self.btn_all, self.btn_fit_sel, self.cb_drone))
        cl.addWidget(self.map_status)
        self.map = MapWidget(center)
        self.map.message.connect(self._on_map_message)
        # Lista materiałów z jednego miejsca – nie blokuje okna (podgląd i odtwarzacz działają)
        self.place_list = PlaceList(self.map)
        self.place_list.hovered.connect(lambda mid: self.select(mid))
        self.place_list.chosen.connect(lambda mid: self.select(mid))
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self.map, activated=self.place_list.dismiss)
        cl.addWidget(self.map, 1)

        # Podgląd
        self.preview = PreviewPanel(self.catalog, self)
        self.preview.fitRequested.connect(lambda mid: self.select(mid, fit=True))
        self.preview.playbackAt.connect(self._on_playback)

        split = splitter(Qt.Orientation.Horizontal, "map_columns", left, center, self.preview,
                         sizes=[330, 820, 360], stretch=[0, 3, 1])
        self._split = split
        self._sized = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(split)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._sized and self.width() > 200:
            # proporcje paneli zależne od szerokości okna (także ekrany 1024 px)
            w = self._split.width()
            self._split.setSizes([int(w * 0.24), int(w * 0.50), w - int(w * 0.24) - int(w * 0.50)])
            self._sized = True

    def _make_list(self) -> QTreeWidget:
        t = QTreeWidget(self)
        t.setHeaderLabels(["Nazwa", "Typ", "Data wykonania", "Kategoria", "Stan"])
        t.setRootIsDecorated(False)
        t.setUniformRowHeights(True)
        t.setColumnWidth(0, 160)
        t.setColumnWidth(1, 60)
        t.setColumnWidth(2, 125)
        t.itemSelectionChanged.connect(lambda tree=t: self._on_list_select(tree))
        t.itemDoubleClicked.connect(lambda item, _c: self.select(item.data(0, Qt.ItemDataRole.UserRole), fit=True))
        return t

    # ══ Filtry ═════════════════════════════════════════════════
    def filters(self, for_map: bool = False) -> cat.Filters:
        return cat.Filters(
            photos=self.cb_photos.isChecked(), videos=self.cb_videos.isChecked(),
            date_from=self.date_from.value(), date_to=self.date_to.value(),
            category=self.category.currentData(), town=self.town.currentData(), event=self.event.currentData(),
            text=self.search.text())

    def _load_filter_values(self) -> None:
        for combo, column, label in ((self.town, "town", "Wszystkie miejscowości"),
                                     (self.event, "event_name", "Wszystkie wydarzenia i zlecenia")):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(label, None)
            for v in self.catalog.distinct(column):
                combo.addItem(v, v)
            idx = combo.findData(current)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)

    def clear_filters(self) -> None:
        for w in (self.cb_photos, self.cb_videos):
            w.blockSignals(True)
            w.setChecked(True)
            w.blockSignals(False)
        for w in (self.date_from, self.date_to):
            w.setText("")
        for combo in (self.category, self.town, self.event):
            combo.setCurrentIndex(0)
        self.search.clear()
        self._on_layers()

    def _on_layers(self) -> None:
        self.map.send("layers", photos=self.cb_photos.isChecked(), videos=self.cb_videos.isChecked())
        self._filter_timer.start()

    def _apply_filters(self) -> None:
        for w in (self.date_from, self.date_to):
            w.edit.setStyleSheet("" if not w.text().strip() or w.value() else "color: #b00020;")
        self._refresh_lists()
        self._send_view_data()

    # ══ Listy ══════════════════════════════════════════════════
    def _refresh_lists(self) -> None:
        flt = self.filters()
        for tree, located in ((self.list_located, True), (self.list_missing, False)):
            rows = self.catalog.query_list(flt, located=located, limit=LIST_LIMIT)
            tree.blockSignals(True)
            tree.clear()
            items = []
            for r in rows:
                date_txt = (r["captured_at"] or "").replace("T", " ")[:16] or "nieznana"
                state = r["status"]
                if r["kind"] == cat.KIND_VIDEO and r["lat"] is None:
                    state = f"wymaga danych: {r['track_status'] or 'brak SRT'}"
                elif r["kind"] == cat.KIND_PHOTO and r["lat"] is None and state == cat.STATUS_OK:
                    state = "brak GPS w EXIF"
                item = QTreeWidgetItem([r["name"], r["kind"], date_txt,
                                        cat.CATEGORY_LABELS.get(r["category"], "—") if r["category"] else "—", state])
                item.setData(0, Qt.ItemDataRole.UserRole, r["id"])
                item.setToolTip(0, r["main_path"])
                items.append(item)
            tree.addTopLevelItems(items)
            tree.blockSignals(False)
        n_loc, n_miss = self.catalog.count(flt, True), self.catalog.count(flt, False)
        self.lists.setTabText(0, f"Na mapie ({n_loc})")
        self.lists.setTabText(1, f"Bez lokalizacji ({n_miss})")
        note = []
        if n_loc > LIST_LIMIT or n_miss > LIST_LIMIT:
            note.append(f"Listy pokazują najnowsze {LIST_LIMIT} pozycji – zawęź filtry, aby zobaczyć resztę.")
        if not self.catalog.totals().get("razem"):
            note.append("Katalog jest pusty – kliknij „Skanuj komputer”.")
        self.list_info.setText(" ".join(note))

    def _on_list_select(self, tree: QTreeWidget) -> None:
        items = tree.selectedItems()
        if items:
            self.select(items[0].data(0, Qt.ItemDataRole.UserRole), fit=False, from_list=True)

    # ══ Mapa ═══════════════════════════════════════════════════
    def _on_map_message(self, m: dict) -> None:
        kind = m.get("type")
        if kind == "ready":
            p = provider_from_settings(self.settings)
            self.map.send("init", tileUrl=p.url, attribution=p.attribution, maxZoom=p.max_zoom,
                          theme="dark" if self.dark else "light", bbox=self.catalog.bounds(self.filters()))
            self.map.flush()
            self.map.send("layers", photos=self.cb_photos.isChecked(), videos=self.cb_videos.isChecked())
        elif kind == "view":
            try:
                self.view = {k: float(m[k]) for k in ("s", "w", "n", "e")}
                self.view["zoom"] = int(m["zoom"])
            except (KeyError, TypeError, ValueError):
                return
            self._send_view_data()
        elif kind == "needTracks":
            ids = [int(i) for i in (m.get("ids") or []) if isinstance(i, (int, float))][:5000]
            for i in range(0, len(ids), MAX_TRACKS_PER_MESSAGE):
                tracks = self.catalog.display_tracks(ids[i:i + MAX_TRACKS_PER_MESSAGE])
                self.map.send("tracks", tracks={str(k): v for k, v in tracks.items()})
        elif kind == "pick":
            try:
                self._pick(float(m["lat"]), float(m["lon"]), int(m["zoom"]))
            except (KeyError, TypeError, ValueError):
                pass
        elif kind == "tiles":
            self.map_status.setText("" if m.get("ok") else "Podkład mapy niedostępny – materiały działają lokalnie.")

    def _send_view_data(self) -> None:
        if not self.view or not self.map.ready:
            return
        v = self.view
        flt = self.filters()
        # zapas wokół widoku, by przesuwanie nie pokazywało pustych brzegów
        dl, dn = (v["n"] - v["s"]) * 0.25, (v["e"] - v["w"]) * 0.25
        rows = self.catalog.query_points(flt, (v["s"] - dl, v["w"] - dn, v["n"] + dl, v["e"] + dn), limit=200000)
        photos = [(r["id"], r["lat"], r["lon"]) for r in rows if r["kind"] == cat.KIND_PHOTO]
        videos = [(r["id"], r["lat"], r["lon"], 1 if r["track_points"] else 0) for r in rows if r["kind"] == cat.KIND_VIDEO]
        thinned = False
        if len(photos) > MAX_POINTS_IN_VIEW:
            photos = thin_latlon(photos, v["zoom"], MAX_POINTS_IN_VIEW)
            thinned = True
        if len(videos) > MAX_POINTS_IN_VIEW:
            keep = {r[0] for r in thin_latlon([(i, a, b) for i, a, b, _t in videos], v["zoom"], MAX_POINTS_IN_VIEW)}
            videos = [x for x in videos if x[0] in keep]
            thinned = True
        self.map.send("data", photos=photos, videos=videos)
        txt = f"W widoku: {len([r for r in rows if r['kind'] == cat.KIND_PHOTO])} zdjęć, " \
              f"{len([r for r in rows if r['kind'] == cat.KIND_VIDEO])} filmów"
        if thinned:
            txt += " (gęste skupiska rysowane uproszczone – kliknięcie pokaże wszystkie)"
        if not self.map_status.text().startswith("Podkład"):
            self.map_status.setText(txt)

    def _pick(self, lat: float, lon: float, zoom: int) -> None:
        tol = max(1.0, 8 * meters_per_px(lat, zoom))
        flt = self.filters()
        hits = self.catalog.pick(flt, lat, lon, tol)
        if not hits:
            self.place_list.dismiss()          # kliknięcie w puste miejsce mapy zamyka listę
            return
        if len(hits) == 1:
            self.place_list.dismiss()
            self.select(hits[0]["id"])
            return
        self.place_list.show_items(hits, self.map.mapFromGlobal(QCursor.pos()))

    def select(self, material_id: int | None, fit: bool = False, from_list: bool = False) -> None:
        if material_id is None:
            return
        m = self.catalog.material(int(material_id))
        if m is None:
            return
        self.selected_id = m["id"]
        if not (self.preview.material and self.preview.material.get("id") == m["id"]
                and self.preview.material.get("main_path") == m["main_path"]):
            self.preview.show_material(m)
        if m.get("lat") is not None:
            payload = {"id": m["id"], "kind": m["kind"], "lat": m["lat"], "lon": m["lon"],
                       "bbox": [m["min_lat"], m["min_lon"], m["max_lat"], m["max_lon"]]}
            if m["kind"] == cat.KIND_VIDEO:
                payload["segments"] = self.catalog.display_tracks([m["id"]]).get(m["id"], [])
            self.map.send("select", material=payload, fit=fit)
        if not from_list:
            self._select_in_lists(m["id"])

    def _select_in_lists(self, mid: int) -> None:
        for tree in (self.list_located, self.list_missing):
            tree.blockSignals(True)
            tree.clearSelection()
            for i in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(i)
                if item.data(0, Qt.ItemDataRole.UserRole) == mid:
                    item.setSelected(True)
                    tree.scrollToItem(item)
                    self.lists.setCurrentWidget(tree)
                    break
            tree.blockSignals(False)

    def fit_all(self) -> None:
        bbox = self.catalog.bounds(self.filters())
        if bbox:
            self.map.send("fit", bbox=list(bbox))
        else:
            QMessageBox.information(self, "Mapa", "Brak materiałów z lokalizacją dla aktywnych filtrów.")

    def set_theme(self, dark: bool) -> None:
        self.dark = dark
        self.map.send("theme", theme="dark" if dark else "light")

    def refresh_after_change(self, ids: list[int] | None = None) -> None:
        """Po sortowaniu: odśwież listy, mapę i podgląd bez skanowania dysków."""
        self._load_filter_values()
        self._refresh_lists()
        self.map.send("reset")
        self._drone_shown = False
        if self.selected_id is not None and (ids is None or self.selected_id in ids):
            self.preview.material = None
            self.select(self.selected_id)

    # ══ Skanowanie ═════════════════════════════════════════════
    def _busy(self) -> bool:
        return bool((self.scanner and self.scanner.running) or (self.refresher and self.refresher.running))

    def start_scan(self, resume: bool = False) -> None:
        if self._busy():
            return
        self.scanner = Scanner(self.catalog, self.settings, on_progress=lambda p: self._poster.post(p))
        self.scanner.start(resume=resume)
        self.scan_status.setText("Wznawianie skanowania…" if resume else "Rozpoczynanie skanowania…")
        self.scan_progress.setRange(0, 0)
        self._update_scan_buttons(running=True)

    def cancel_scan(self) -> None:
        if self.refresher and self.refresher.running:
            self.refresher.cancel()
            self.scan_status.setText("Anulowanie – kończę bieżący folder, pozostałe zostaną bez zmian…")
        elif self.scanner:
            self.scanner.cancel()
            self.scan_status.setText("Anulowanie – kończę bieżący folder…")

    # ══ Odświeżanie biblioteki ═════════════════════════════════
    def refresh_library(self) -> None:
        """Ponowna weryfikacja zaindeksowanych folderów w tle (z postępem i anulowaniem)."""
        if self._busy():
            return
        self.place_list.dismiss()
        self.refresher = LibraryRefresher(self.catalog, on_progress=lambda p: self._poster.post(p))
        self.refresher.start()
        self.scan_status.setText("Odświeżanie biblioteki – sprawdzanie zaindeksowanych folderów…")
        self.scan_progress.setRange(0, 0)
        self._update_scan_buttons(running=True)

    def _on_refresh_event(self, prog: RefreshProgress) -> None:
        if not (prog.finished or prog.cancelled):
            if prog.total:
                self.scan_progress.setRange(0, prog.total)
                self.scan_progress.setValue(prog.done)
            self.scan_status.setText(f"Odświeżanie: folderów {prog.done} z {prog.total} · {prog.summary}")
            self.scan_folder.setText(prog.current)
            return
        self.scan_progress.setRange(0, 1)
        self.scan_progress.setValue(1 if prog.finished else 0)
        self.scan_folder.setText("")
        head = "Biblioteka odświeżona" if prog.finished else \
            f"Odświeżanie anulowane (sprawdzono {prog.done} z {prog.total} folderów – pozostałe bez zmian)"
        self.scan_status.setText(f"{head}. {prog.summary}.")
        self._update_scan_buttons(running=False)
        self._after_library_change(set(prog.removed_ids), set(prog.changed_ids))
        text = prog.summary + "."
        if prog.unavailable_dirs:
            shown = "\n".join(f"• {d}" for d in prog.unavailable_dirs[:8])
            more = f"\n… i {len(prog.unavailable_dirs) - 8} więcej" if len(prog.unavailable_dirs) > 8 else ""
            text += ("\n\nNiedostępne foldery (odłączony dysk, brak uprawnień) – wpisy zachowano i oznaczono "
                     f"jako niedostępne:\n{shown}{more}")
        if prog.cancelled:
            text = head + ".\n\n" + text
        QMessageBox.information(self, "Odśwież bibliotekę", text)

    # ── Dron w bieżącej chwili filmu ──
    def _on_drone_toggled(self, on: bool) -> None:
        self.settings.set("map_drone_arrow", bool(on))
        self.settings.save()
        self._on_playback(*self._last_playback)

    def _timeline(self, material_id: int) -> FlightTimeline:
        tl = self._timelines.get(material_id)
        if tl is None:
            try:
                samples = self.catalog.track_samples(material_id)
            except Exception:  # noqa: BLE001 – brak danych = brak strzałki, bez przerywania odtwarzania
                samples = None
            tl = FlightTimeline(samples)
            if len(self._timelines) > 20:
                self._timelines.clear()
            self._timelines[material_id] = tl
        return tl

    def _on_playback(self, material_id: int, seconds: float) -> None:
        self._last_playback = (material_id, seconds)
        pos = None
        if self.cb_drone.isChecked() and material_id >= 0 and seconds >= 0:
            pos = self._timeline(material_id).at(seconds)
        if pos is None:
            if self._drone_shown:
                self.map.send("drone", position=None)
                self._drone_shown = False
            return
        payload = {"lat": round(pos.lat, 7), "lon": round(pos.lon, 7),
                   "heading": None if pos.heading is None else round(pos.heading, 1)}
        self.map.send("drone", position=payload, follow=True)
        self._drone_shown = True

    def _after_library_change(self, removed: set[int], changed: set[int]) -> None:
        """Odświeża listy, mapę, liczniki i podgląd – z zachowaniem aktywnych filtrów."""
        self._load_filter_values()
        self._refresh_lists()
        self.map.send("reset")
        self._drone_shown = False
        current = self.selected_id
        if current is not None and (current in removed or not self.catalog.exists(current)):
            self.selected_id = None
            self.preview.show_material(None)       # czyści podgląd i zatrzymuje odtwarzanie
        elif current is not None and current in changed:
            self.preview.material = None
            self.select(current)
        elif current is not None:
            self.select(current)                    # przywróć podświetlenie po „reset” mapy
        self._update_scan_buttons(running=False)

    def _update_scan_buttons(self, running: bool = False) -> None:
        can_resume = not running and self.catalog.get_state("scan_status") in ("przerwane", "trwa") \
            and self.catalog.queue_pending() > 0
        self.btn_scan.setEnabled(not running)
        self.btn_refresh.setEnabled(not running and bool(self.catalog.totals().get("razem")))
        self.btn_cancel.setEnabled(running)
        self.btn_resume.setEnabled(can_resume)
        self.btn_scan_settings.setEnabled(not running)
        if not running and not self.scan_status.text():
            t = self.catalog.totals()
            self.scan_status.setText(f"W katalogu: {materials_word(t.get('razem', 0))}"
                                     + (" · skanowanie przerwane – można wznowić" if can_resume else ""))

    def _on_scan_event(self, prog) -> None:
        if isinstance(prog, RefreshProgress):
            self._on_refresh_event(prog)
            return
        self._last_run = prog.run
        done, pending = prog.dirs_done, prog.dirs_pending
        if prog.finished or prog.cancelled:
            self.scan_progress.setRange(0, 1)
            self.scan_progress.setValue(1 if prog.finished else 0)
            head = "Skanowanie zakończone" if prog.finished else "Skanowanie przerwane (można wznowić)"
            missing = prog.finalize.get("brak_pliku", 0) if prog.finalize else 0
            self.scan_status.setText(
                f"{head}: folderów {done}, nowe {prog.new}, zmienione {prog.changed}, bez zmian {prog.unchanged}, "
                f"pominięte {prog.skipped}" + (f", zniknęło {missing}" if missing else "") + ".")
            self.scan_folder.setText("")
            self._update_scan_buttons(running=False)
            self._load_filter_values()
            self._refresh_lists()
            self.map.send("reset")
            self._drone_shown = False
            if not self._had_located:            # pierwsze materiały na mapie – pokaż je
                bbox = self.catalog.bounds(self.filters())
                if bbox:
                    self.map.send("fit", bbox=list(bbox))
                    self._had_located = True
            self.scanFinished.emit()
            return
        if pending:
            self.scan_progress.setRange(0, done + pending)
            self.scan_progress.setValue(done)
        self.scan_status.setText(f"Folderów: {done} (w kolejce {pending}) · znalezione materiały: "
                                 f"{prog.materials_seen} (nowe {prog.new}, zmienione {prog.changed}) · "
                                 f"pominięte: {prog.skipped}")
        self.scan_folder.setText(prog.current)
        if prog.new or prog.changed:
            if done % 200 == 0:
                self._refresh_lists()
                self._send_view_data()

    def _scan_settings(self) -> None:
        ScanSettingsDialog(self, self.settings).exec()

    def _show_skips(self) -> None:
        run = self._last_run or self.catalog.current_run()
        SkipsDialog(self, self.catalog.skip_summary(run), self.catalog.skips(run, 2000)).exec()

    def shutdown(self) -> None:
        if self.refresher and self.refresher.running:
            self.refresher.cancel()               # przerywa przed kolejnym folderem – nic nie jest niekompletne
            self.refresher.wait(5.0)
        if self.scanner and self.scanner.running:
            self.scanner.cancel()
            self.scanner.wait(5.0)     # zapis stanu „przerwane”, aby można było wznowić
        self.preview.show_material(None)
