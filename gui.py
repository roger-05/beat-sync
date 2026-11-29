from PIL import Image
from PySide6.QtCore import QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QPushButton, QSlider, QSpinBox, QVBoxLayout, QWidget)

from bpm_detector import list_sources

THUMB = 72
POSITIONS = [("Bottom right", "bottom-right"), ("Bottom left", "bottom-left"),
             ("Top right", "top-right"), ("Top left", "top-left"), ("Center", "center"),
             ("Bounce (DVD logo)", "bounce")]
CUSTOM_POS_LABEL = "Custom (dragged)"


def thumbnail(path, size=THUMB):
    """GIF の最初のコマだけを小さな QPixmap にする（先頭コマ以外はデコードしない）。"""
    with Image.open(path) as im:
        im = im.convert("RGBA")
    im.thumbnail((size, size))
    data = im.tobytes()
    return QPixmap.fromImage(QImage(data, im.width, im.height, im.width * 4, QImage.Format_RGBA8888))


class SettingsWindow(QWidget):
    def __init__(self, ctl, hide_on_close=False):
        super().__init__()
        self.ctl = ctl
        self.hide_on_close = hide_on_close
        self.setWindowTitle("Beat Sync")
        self.resize(480, 840)

        root = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setWordWrap(True)
        f = self.status.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.status.setFont(f)
        root.addWidget(self.status)

        root.addWidget(self._build_gifs())
        root.addWidget(self._build_tempo())
        root.addWidget(self._build_overlay())
        root.addWidget(self._build_audio())

        self._size_timer = QTimer(self)          # デバウンス: スライダーを動かすたびに GIF を再デコードしないため
        self._size_timer.setSingleShot(True)
        self._size_timer.setInterval(300)
        self._size_timer.timeout.connect(lambda: self.ctl.set_height(self.size_slider.value()))
        self._status_timer = QTimer(self)        # ウィンドウが見えている間だけ動かす
        self._status_timer.setInterval(500)
        self._status_timer.timeout.connect(self.refresh_status)
        self.refresh_status()
        ctl.overlay.moved.connect(lambda _pos: self.sync_pos())    # ドラッグで位置が変わったら表示を合わせる

    # --- 各セクションの構築 -----------------------------------------------
    def _build_gifs(self):
        box = QGroupBox("GIF")
        lay = QVBoxLayout(box)
        self.list = QListWidget()
        self.list.setIconSize(QSize(THUMB, THUMB))
        self.list.setMinimumHeight(200)
        self.list.currentItemChanged.connect(self._on_gif_selected)
        lay.addWidget(self.list)

        row = QHBoxLayout()
        add = QPushButton("Add GIF...")
        add.clicked.connect(self._add_gif)
        folder = QPushButton("Open folder")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.ctl.gifs_dir))))
        row.addWidget(add)
        row.addWidget(folder)
        row.addStretch()
        lay.addLayout(row)

        hint = QLabel("Playback follows the detected audio BPM by default. Enable the override in Tempo to set a custom BPM.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        lay.addWidget(hint)
        self.populate_gifs()
        return box

    def _build_tempo(self):
        box = QGroupBox("Tempo")
        lay = QVBoxLayout(box)
        self.override = QCheckBox("Override detected BPM with the custom BPM")
        self.override.setChecked(self.ctl.s["override_bpm"])
        self.override.toggled.connect(self.ctl.set_override)
        lay.addWidget(self.override)
        row = QHBoxLayout()
        row.addWidget(QLabel("Custom BPM:"))
        self.custom = QSpinBox()
        self.custom.setRange(30, 300)
        self.custom.setValue(self.ctl.s["custom_bpm"])
        self.custom.valueChanged.connect(self.ctl.set_custom_bpm)
        row.addWidget(self.custom)
        row.addStretch()
        lay.addLayout(row)
        hint = QLabel("While override is on, the GIF playback is at the rate of the custom BPM instead of the BPM detected from the music.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        lay.addWidget(hint)
        return box

    def _build_overlay(self):
        box = QGroupBox("Overlay")
        form = QFormLayout(box)
        c = self.ctl
        self.on = QCheckBox("Show overlay while music plays")
        self.on.setChecked(c.s["overlay_on"])
        self.on.toggled.connect(c.set_overlay_on)
        form.addRow(self.on)
        self.preview = QCheckBox("Always show (preview, also when silent)")
        self.preview.setChecked(c.s["preview"])
        self.preview.toggled.connect(c.set_preview)
        form.addRow(self.preview)
        self.unlock = QCheckBox("Move mode: drag the overlay with the left mouse button")
        self.unlock.toggled.connect(self._set_move_mode)  # 保存はしない。起動時は常にロック（クリック透過）状態
        form.addRow(self.unlock)

        self.opacity = QSlider(Qt.Horizontal)
        self.opacity.setRange(10, 100)
        self.opacity.setValue(round(c.s["opacity"] * 100))
        self.opacity.valueChanged.connect(lambda v: c.set_opacity(v / 100))
        translucent, opaque = QPushButton("Translucent"), QPushButton("Opaque")
        translucent.clicked.connect(lambda: self.opacity.setValue(60))
        opaque.clicked.connect(lambda: self.opacity.setValue(100))
        row = QHBoxLayout()
        row.addWidget(self.opacity, 1)
        row.addWidget(translucent)
        row.addWidget(opaque)
        form.addRow("Opacity", row)

        self.size_slider = QSlider(Qt.Horizontal)
        self.size_slider.setRange(80, 800)
        self.size_slider.setValue(c.s["height"] or 240)
        self.size_label = QLabel(f"{self.size_slider.value()} px")
        self.size_slider.valueChanged.connect(self._on_size_changed)
        row = QHBoxLayout()
        row.addWidget(self.size_slider, 1)
        row.addWidget(self.size_label)
        form.addRow("Height", row)

        self.pos = QComboBox()
        for label, value in POSITIONS:
            self.pos.addItem(label, value)
        self.pos.currentIndexChanged.connect(lambda: c.set_pos(self.pos.currentData()))
        self.sync_pos()
        form.addRow("Position", self.pos)

        self.bounce = QSlider(Qt.Horizontal)
        self.bounce.setRange(30, 600)
        self.bounce.setValue(c.s["bounce_speed"])
        self.bounce_label = QLabel(f"{self.bounce.value()} px/s")
        self.bounce.valueChanged.connect(self._on_bounce_changed)
        row = QHBoxLayout()
        row.addWidget(self.bounce, 1)
        row.addWidget(self.bounce_label)
        form.addRow("Bounce speed", row)

        self.screen_box = QComboBox()
        for s in QApplication.screens():
            g = s.geometry()
            self.screen_box.addItem(f"{s.name()} ({g.width()}x{g.height()})", s.name())
        self.screen_box.setCurrentIndex(max(0, self.screen_box.findData(c.s["screen"])))
        self.screen_box.currentIndexChanged.connect(lambda: c.set_screen(self.screen_box.currentData()))
        form.addRow("Monitor", self.screen_box)

        self.bypass = QCheckBox("Bypass window manager")
        self.bypass.setChecked(c.s["bypass_wm"])
        self.bypass.toggled.connect(c.set_bypass_wm)
        form.addRow(self.bypass)
        note = QLabel("For tiling compositors such as Hyprland: the overlay has to be floating to be moved or to bounce. "
                      "Either enable this option, or add a window rule.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        form.addRow(note)
        return box

    def _build_audio(self):
        box = QGroupBox("Audio source")
        row = QHBoxLayout(box)
        self.source = QComboBox()
        self.source.currentIndexChanged.connect(self._on_source_changed)
        row.addWidget(self.source, 1)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh_sources)
        row.addWidget(refresh)
        box.setEnabled(not self.ctl.fake)
        self.populate_sources()
        return box

    # --- 一覧の作成・同期 -------------------------------------------------
    def populate_gifs(self):
        self.list.blockSignals(True)
        self.list.clear()
        current = self.ctl.current_entry()
        for e in self.ctl.entries:
            try:
                icon = QIcon(thumbnail(e.path))
            except Exception:
                icon = QIcon()
            item = QListWidgetItem(icon, self._label(e))
            item.setData(Qt.UserRole, e.path.name)
            self.list.addItem(item)
            if current and e is current:
                self.list.setCurrentItem(item)
        self.list.blockSignals(False)

    def populate_sources(self):
        self.source.blockSignals(True)
        self.source.clear()
        self.source.addItem("Automatic (default output)", None)
        try:
            for s in list_sources():
                if s.endswith(".monitor"):
                    self.source.addItem(s, s)
        except Exception:
            pass
        self.source.setCurrentIndex(max(0, self.source.findData(self.ctl.s["source"])))
        self.source.blockSignals(False)

    def sync_pos(self):
        """Controller の位置設定をコンボボックスに反映する。ドラッグで決めた座標は『Custom』項目として出す。"""
        pos = self.ctl.s["pos"]
        self.pos.blockSignals(True)
        if "," in pos:
            if self.pos.count() == len(POSITIONS):
                self.pos.addItem(CUSTOM_POS_LABEL, pos)
            last = self.pos.count() - 1
            self.pos.setItemData(last, pos)
            self.pos.setCurrentIndex(last)
        else:
            self.pos.setCurrentIndex(max(0, self.pos.findData(pos)))
        self.pos.blockSignals(False)

    def _label(self, e):
        return e.name

    def _selected_entry(self):
        item = self.list.currentItem()
        return self.ctl.entry_by_name(item.data(Qt.UserRole)) if item else None

    # --- イベントハンドラ -------------------------------------------------
    def _on_gif_selected(self, *_):
        e = self._selected_entry()
        if e:
            self.ctl.select_gif(e)

    def _add_gif(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Add GIF", "", "GIF images (*.gif)")
        for p in paths:
            self.ctl.add_gif(p)
        if paths:
            self.populate_gifs()

    def _on_bounce_changed(self, value):
        self.bounce_label.setText(f"{value} px/s")
        self.ctl.set_bounce_speed(value)

    def _on_size_changed(self, value):
        self.size_label.setText(f"{value} px")
        self._size_timer.start()

    def _refresh_sources(self):
        self.populate_sources()
        self.ctl.set_source(self.source.currentData())    # キャプチャを作り直し、『Automatic』を解決し直す

    def _set_move_mode(self, on):
        if on:
            self.show()
            self.raise_()
            self.ctl.set_unlocked(on, (self.windowTitle(), self.frameGeometry()))
        else:
            self.ctl.set_unlocked(on)

    def _on_source_changed(self, *_):
        self.ctl.set_source(self.source.currentData())

    def refresh_status(self):
        self.status.setText(self.ctl.status_text())

    # --- ウィンドウの挙動 -------------------------------------------------
    def showEvent(self, event):
        self._status_timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._status_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        if self.hide_on_close:
            event.ignore()
            self.hide()
        else:
            QApplication.quit()
