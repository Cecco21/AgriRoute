import sys
import json
import socket
import datetime
import math
import os
import numpy as np
from pyproj import Transformer
from shapely.geometry import Polygon, LineString, MultiLineString, Point
from shapely.affinity import rotate
from shapely.ops import nearest_points

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal, QRectF
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPolygonF,
    QLinearGradient, QRadialGradient, QPainterPath
)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QSlider, QPushButton, QGroupBox,
    QMessageBox, QListWidget, QInputDialog
)

transformer = Transformer.from_crs("EPSG:4326", "EPSG:32632", always_xy=True)
ESP_FLASH_FILE = "esp32_flash_memory.json"
ESP_FIELDS_FILE = "esp32_fields_db.json"

APP_SYNC_PORT = 5055      # Porta su cui l'App riceve i pacchetti dalla ESP32
ESP_COMMAND_PORT = 5056   # Porta su cui la ESP32 ascolta "SYNC_NOW" dall'App


class ESPCommandListener(QThread):
    """Ascolta richieste di sincronizzazione Wi-Fi dall'App di casa."""
    sync_requested = pyqtSignal()

    def __init__(self, port=ESP_COMMAND_PORT):
        super().__init__()
        self.port = port
        self.running = True

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.settimeout(0.5)
        while self.running:
            try:
                data, _ = sock.recvfrom(1024)
                msg = json.loads(data.decode("utf-8"))
                if msg.get("cmd") == "SYNC_NOW":
                    self.sync_requested.emit()
            except socket.timeout:
                pass
            except Exception:
                pass
        sock.close()

    def stop(self):
        self.running = False
        self.wait()


class FieldPhysics:
    @staticmethod
    def _get_safe_inner_poly(poly, margin):
        if not poly.is_valid:
            poly = poly.buffer(0)
        safe = poly.buffer(-margin)
        if safe.is_empty or safe.area < 15.0:
            safe = poly.buffer(-max(2.5, margin * 0.5))
            if safe.is_empty:
                safe = poly.buffer(-0.5)
                if safe.is_empty:
                    safe = poly
        if not isinstance(safe, Polygon):
            safe = max(safe.geoms, key=lambda g: g.area)
        return safe

    @staticmethod
    def _clamp_inside(pt_arr, safe_poly):
        p_chk = Point(float(pt_arr[0]), float(pt_arr[1]))
        if not safe_poly.covers(p_chk):
            _, snapped = nearest_points(p_chk, safe_poly)
            return np.array([snapped.x, snapped.y], dtype=float)
        return pt_arr

    @staticmethod
    def _connect_waypoints_inside(waypoints, safe_poly, obstacles=None, width=5.0):
        """Collega i punti garantendo che nessun segmento di raccordo attraversi rientranze esterne."""
        if not waypoints:
            return []

        ring = safe_poly.exterior
        ring_len = ring.length
        dense_pts = [waypoints[0]]

        def avoid_obstacles(pt_xy):
            adj = np.array([pt_xy[0], pt_xy[1]], dtype=float)
            if obstacles:
                for obs in obstacles:
                    oc = np.array([obs["x"], obs["y"]])
                    safe_d = obs["radius"] + (width / 2.0) + 1.5
                    vec = adj - oc
                    d = np.linalg.norm(vec)
                    if d < safe_d:
                        push = vec / d if d > 1e-4 else np.array([1.0, 0.0])
                        adj = oc + push * safe_d
            return FieldPhysics._clamp_inside(adj, safe_poly)

        for i in range(len(waypoints) - 1):
            p1 = waypoints[i]
            p2 = waypoints[i + 1]
            seg = LineString([p1, p2])

            # Se il segmento attraversa una rientranza concava uscendo da safe_poly,
            # seguiamo il bordo interno di safe_poly lungo l'arco più corto
            if not safe_poly.buffer(0.05).covers(seg) and ring_len > 1.0:
                d1 = ring.project(Point(p1))
                d2 = ring.project(Point(p2))
                diff = (d2 - d1) % ring_len
                if diff <= ring_len / 2.0:
                    arc_dists = np.linspace(0.0, diff, max(int(diff / 0.8), 4))
                    arc_pts = [ring.interpolate((d1 + step) % ring_len) for step in arc_dists]
                else:
                    back_diff = ring_len - diff
                    arc_dists = np.linspace(0.0, back_diff, max(int(back_diff / 0.8), 4))
                    arc_pts = [ring.interpolate((d1 - step) % ring_len) for step in arc_dists]

                for ap in arc_pts[1:]:
                    adj = avoid_obstacles((ap.x, ap.y))
                    dense_pts.append((float(adj[0]), float(adj[1])))
            else:
                dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                steps = max(int(dist / 0.8), 2)
                for t in np.linspace(0.0, 1.0, steps)[1:]:
                    px = (1.0 - t) * p1[0] + t * p2[0]
                    py = (1.0 - t) * p1[1] + t * p2[1]
                    adj = avoid_obstacles((px, py))
                    dense_pts.append((float(adj[0]), float(adj[1])))

        return dense_pts

    @staticmethod
    def generate_hidden_obstacles(poly):
        minx, miny, maxx, maxy = poly.bounds
        obs_types = [("Albero", 5.0), ("Traliccio", 3.5), ("Masso/Pozzo", 4.2)]
        obs_list = []
        n_obs = np.random.randint(2, 5)
        for idx in range(n_obs):
            for _ in range(45):
                rx = np.random.uniform(minx + 16, maxx - 16)
                ry = np.random.uniform(miny + 16, maxy - 16)
                if poly.buffer(-12).contains(Point(rx, ry)):
                    otype, rad = obs_types[idx % len(obs_types)]
                    obs_list.append({"x": float(rx), "y": float(ry), "radius": rad, "type": otype})
                    break
        return obs_list

    @staticmethod
    def build_perimeter_trajectory(poly, width=5.0):
        inset = FieldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        coords = list(inset.exterior.coords)
        waypoints = [(float(x), float(y)) for x, y in coords]
        return FieldPhysics._connect_waypoints_inside(waypoints, inset, obstacles=None, width=width)

    @staticmethod
    def build_headland_trajectory(poly, width=5.0, obstacles=None):
        """Metodo Classico: 2 giri completi di capezzagna lungo il confine + passate interne sequenziali."""
        safe_poly = FieldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        waypoints = []

        for ring_idx in range(2):
            ring_poly = poly.buffer(-width * (ring_idx + 0.5) - 2.5)
            if ring_poly.is_empty:
                continue
            polys = [ring_poly] if isinstance(ring_poly, Polygon) else list(ring_poly.geoms)
            for p in polys:
                if isinstance(p, Polygon) and not p.is_empty:
                    for x, y in p.exterior.coords:
                        pt = FieldPhysics._clamp_inside(np.array([x, y], dtype=float), safe_poly)
                        waypoints.append((float(pt[0]), float(pt[1])))

        inner_poly = poly.buffer(-width * 2.0 - 2.5)
        if inner_poly.is_empty:
            return FieldPhysics._connect_waypoints_inside(waypoints, safe_poly, obstacles=obstacles, width=width)

        centroid = inner_poly.centroid
        min_rect = inner_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        angle_rad = np.arctan2(longest_vec[1], longest_vec[0])

        rot_poly = rotate(inner_poly, -angle_rad, use_radians=True, origin=centroid)
        minx, miny, maxx, maxy = rot_poly.bounds
        y_coords = np.arange(miny + width * 0.25, maxy, width)

        swaths_rot = []
        for y in y_coords:
            inter = rot_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
            if isinstance(inter, LineString) and not inter.is_empty:
                swaths_rot.append(inter)
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    if not g.is_empty and g.length > 0.5:
                        swaths_rot.append(g)

        swaths = [rotate(s, angle_rad, use_radians=True, origin=centroid) for s in swaths_rot]
        for i, line in enumerate(swaths):
            c = list(line.coords)
            ordered_c = c[::-1] if i % 2 == 1 else c
            for x, y in ordered_c:
                pt = FieldPhysics._clamp_inside(np.array([x, y], dtype=float), safe_poly)
                waypoints.append((float(pt[0]), float(pt[1])))

        return FieldPhysics._connect_waypoints_inside(waypoints, safe_poly, obstacles=obstacles, width=width)

    @staticmethod
    def build_work_trajectory(poly, width=5.0, obstacles=None):
        """Metodo Ottimizzato AgriRoute: corsie alterne allineate al lato lungo senza mai uscire dal campo."""
        safe_poly = FieldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        centroid = safe_poly.centroid
        min_rect = safe_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        angle_rad = np.arctan2(longest_vec[1], longest_vec[0])

        rot_poly = rotate(safe_poly, -angle_rad, use_radians=True, origin=centroid)
        minx, miny, maxx, maxy = rot_poly.bounds
        y_coords = np.arange(miny + width * 0.25, maxy, width)
        if len(y_coords) == 0:
            y_coords = np.array([(miny + maxy) / 2.0])

        swaths_rot = []
        for y in y_coords:
            inter = rot_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
            if isinstance(inter, LineString) and not inter.is_empty:
                swaths_rot.append(inter)
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    if not g.is_empty and g.length > 0.5:
                        swaths_rot.append(g)

        swaths = [rotate(s, angle_rad, use_radians=True, origin=centroid) for s in swaths_rot]
        ordered = []
        for i, line in enumerate(swaths[0::2] + swaths[1::2]):
            c = list(line.coords)
            ordered.append(c[::-1] if i % 2 == 1 else c)

        waypoints = []
        for swath in ordered:
            for x, y in swath:
                pt = FieldPhysics._clamp_inside(np.array([x, y], dtype=float), safe_poly)
                waypoints.append((float(pt[0]), float(pt[1])))

        return FieldPhysics._connect_waypoints_inside(waypoints, safe_poly, obstacles=obstacles, width=width)


class TractorFieldCanvas(QWidget):
    simulation_done = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.poly = None
        self.trajectory = []
        self.trail = []
        self.obstacles = []
        self.step = 0
        self.mode_color = QColor("#00F0FF")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.speed_ms = 10
        self.speed_inc = 15

    def set_speed(self, val):
        if val <= 10:
            self.speed_ms = 40 - (val * 3)
            self.speed_inc = 1
        elif val <= 30:
            self.speed_ms = 10
            self.speed_inc = val - 9
        else:
            self.speed_ms = 1
            self.speed_inc = (val - 29) * 3

        if self.timer.isActive():
            self.timer.setInterval(self.speed_ms)

    def preview_field(self, poly, obstacles):
        self.timer.stop()
        self.poly = poly
        self.obstacles = obstacles
        self.trajectory = []
        self.trail = []
        self.step = 0
        self.update()

    def start_run(self, poly, trajectory, obstacles, color_hex):
        self.poly = poly
        self.trajectory = trajectory
        self.obstacles = obstacles
        self.trail = []
        self.step = 0
        self.mode_color = QColor(color_hex)
        self.timer.start(self.speed_ms)

    def _tick(self):
        if self.step < len(self.trajectory):
            nxt = min(self.step + self.speed_inc, len(self.trajectory))
            self.trail.extend(self.trajectory[self.step:nxt])
            self.step = nxt
            self.update()
        else:
            self.timer.stop()
            self.simulation_done.emit()

    def _draw_tractor_icon(self, painter, pos_scr, angle_deg):
        painter.save()
        painter.translate(pos_scr)
        painter.rotate(angle_deg)

        painter.setBrush(QBrush(QColor(0, 0, 0, 110)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(-14, -9, 30, 20), 4, 4)

        painter.setBrush(QBrush(QColor("#111827")))
        painter.setPen(QPen(QColor("#374151"), 1))
        painter.drawRoundedRect(QRectF(-11, -12, 10, 4.5), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(-11, 7.5, 10, 4.5), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(5, -10, 7.5, 3.8), 1.2, 1.2)
        painter.drawRoundedRect(QRectF(5, 6.2, 7.5, 3.8), 1.2, 1.2)

        painter.setBrush(QBrush(QColor("#DC2626")))
        painter.setPen(QPen(QColor("#991B1B"), 1.2))
        painter.drawRoundedRect(QRectF(-2, -5.5, 16, 11), 2.5, 2.5)

        painter.setBrush(QBrush(QColor("#1E293B")))
        painter.setPen(QPen(QColor("#94A3B8"), 1))
        painter.drawRoundedRect(QRectF(-10, -7, 10, 14), 2, 2)
        painter.setBrush(QBrush(QColor("#B91C1C")))
        painter.drawRoundedRect(QRectF(-8.5, -5.5, 7, 11), 1.5, 1.5)

        painter.setBrush(QBrush(QColor(self.mode_color)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(-5, 0), 2, 2)

        painter.restore()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        bg_grad = QRadialGradient(self.width() / 2.0, self.height() / 2.0, max(self.width(), self.height()) * 0.7)
        bg_grad.setColorAt(0.0, QColor("#121D16"))
        bg_grad.setColorAt(1.0, QColor("#080E0B"))
        p.fillRect(self.rect(), QBrush(bg_grad))

        if self.poly is None:
            p.setPen(QColor("#9CA3AF"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Seleziona o genera un campo casuale per iniziare")
            return

        minx, miny, maxx, maxy = self.poly.bounds
        cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
        span = max(maxx - minx, maxy - miny, 1.0)
        scale = (min(self.width(), self.height()) * 0.75) / span
        sx0, sy0 = self.width() / 2.0, self.height() / 2.0

        def to_scr(x, y):
            return QPointF(sx0 + (x - cx) * scale, sy0 - (y - cy) * scale)

        # Griglia topografica GPS
        p.setPen(QPen(QColor(34, 197, 94, 30), 1))
        for gx in np.linspace(cx - span * 0.85, cx + span * 0.85, 12):
            p.drawLine(to_scr(gx, cy - span * 0.85), to_scr(gx, cy + span * 0.85))
        for gy in np.linspace(cy - span * 0.85, cy + span * 0.85, 12):
            p.drawLine(to_scr(cx - span * 0.85, gy), to_scr(cx + span * 0.85, gy))

        pts = [to_scr(x, y) for x, y in self.poly.exterior.coords]
        poly_q = QPolygonF(pts)

        grad_field = QLinearGradient(poly_q.boundingRect().topLeft(), poly_q.boundingRect().bottomRight())
        grad_field.setColorAt(0.0, QColor("#29472B"))
        grad_field.setColorAt(1.0, QColor("#1E3620"))
        p.setBrush(QBrush(grad_field))
        p.setPen(QPen(QColor("#10B981"), 2.2))
        p.drawPolygon(poly_q)

        # Solchi agricoli
        p.save()
        clip_path = QPainterPath()
        clip_path.addPolygon(poly_q)
        p.setClipPath(clip_path)
        p.setPen(QPen(QColor(134, 239, 172, 22), 1))
        brect = poly_q.boundingRect()
        for sy in np.arange(brect.top(), brect.bottom(), 5.0):
            p.drawLine(QPointF(brect.left(), sy), QPointF(brect.right(), sy))
        p.restore()

        for obs in self.obstacles:
            oc = to_scr(obs["x"], obs["y"])
            r_px = max(6, int(obs["radius"] * scale))
            p.setBrush(QBrush(QColor(239, 68, 68, 95)))
            p.setPen(QPen(QColor("#F87171"), 1.5, Qt.PenStyle.DashLine))
            p.drawEllipse(oc, r_px, r_px)

        if len(self.trail) > 1:
            scr_trail = [to_scr(x, y) for x, y in self.trail]
            poly_trail = QPolygonF(scr_trail)

            p.save()
            p.setClipPath(clip_path)
            glow_c = QColor(self.mode_color.red(), self.mode_color.green(), self.mode_color.blue(), 60)
            p.setPen(QPen(glow_c, 6.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPolyline(poly_trail)

            p.setPen(QPen(self.mode_color, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawPolyline(poly_trail)

            cur = scr_trail[-1]
            prev = scr_trail[-2]
            heading_deg = math.degrees(math.atan2(cur.y() - prev.y(), cur.x() - prev.x()))
            self._draw_tractor_icon(p, cur, heading_deg)
            p.restore()


class ESP32BoxWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("📡 SCATOLA MAGNETICA ESP32 (Sensore GPS/IMU Passivo sul Trattore)")
        self.resize(1040, 650)

        self.virtual_fields = self._load_virtual_fields()
        self.random_counter = len(self.virtual_fields)
        self.flash_queue = self._load_flash()
        self.current_sim_payload = None

        main_w = QWidget()
        self.setCentralWidget(main_w)
        layout = QHBoxLayout(main_w)

        left = QVBoxLayout()
        left.setSpacing(8)

        grp_cfg = QGroupBox("1. Selezione Campo & Velocità Sensore")
        gl = QVBoxLayout(grp_cfg)

        gl.addWidget(QLabel("Campo da percorrere:"))
        field_row = QHBoxLayout()
        self.combo_field = QComboBox()
        self.combo_field.addItems(list(self.virtual_fields.keys()))
        self.combo_field.currentIndexChanged.connect(self.on_field_selected)
        field_row.addWidget(self.combo_field, 1)

        self.btn_rename_field = QPushButton("✏️")
        self.btn_rename_field.setToolTip("Rinomina campo")
        self.btn_rename_field.setFixedWidth(34)
        self.btn_rename_field.clicked.connect(self.rename_selected_field)
        field_row.addWidget(self.btn_rename_field)

        self.btn_delete_field = QPushButton("🗑️")
        self.btn_delete_field.setToolTip("Elimina campo")
        self.btn_delete_field.setFixedWidth(34)
        self.btn_delete_field.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white;")
        self.btn_delete_field.clicked.connect(self.delete_selected_field)
        field_row.addWidget(self.btn_delete_field)
        gl.addLayout(field_row)

        self.btn_random_field = QPushButton("🎲 Genera Nuovo Campo Casuale")
        self.btn_random_field.setStyleSheet("background-color: #0284C7; color: white; font-weight: bold; padding: 6px 10px; border: none;")
        self.btn_random_field.clicked.connect(self.generate_random_field)
        gl.addWidget(self.btn_random_field)

        lbl_passive = QLabel("ℹ️ Nota Hardware: La scatola registra solo tracce GPS, ostacoli e altimetria (veicolo e attrezzo vengono associati in App allo scarico).")
        lbl_passive.setWordWrap(True)
        lbl_passive.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        gl.addWidget(lbl_passive)

        gl.addWidget(QLabel("⚡ Velocità Simulazione (1x -> 50x):"))
        self.slider_spd = QSlider(Qt.Orientation.Horizontal)
        self.slider_spd.setRange(1, 50)
        self.slider_spd.setValue(30)
        self.slider_spd.valueChanged.connect(self.on_speed_changed)
        gl.addWidget(self.slider_spd)

        left.addWidget(grp_cfg)

        grp_ops = QGroupBox("2. Registrazioni Scatola ESP32 in Campo")
        go = QVBoxLayout(grp_ops)

        self.btn_perim = QPushButton("1️⃣ Registra Perimetro Campo Nuovo")
        self.btn_perim.setStyleSheet("background-color: #00F0FF; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_perim.clicked.connect(self.run_perimeter)
        go.addWidget(self.btn_perim)

        self.btn_headland = QPushButton("🔄 Lavorazione CLASSICA (2 Giri Capezzagna + Sequenziali)")
        self.btn_headland.setStyleSheet("background-color: #A855F7; color: white; font-weight: bold; padding: 8px; border: none;")
        self.btn_headland.clicked.connect(self.run_headland_classic)
        go.addWidget(self.btn_headland)

        self.btn_unopt = QPushButton("2️⃣ Lavorazione NON Ottimizzata (+ Rilievo Ostacoli/3D)")
        self.btn_unopt.setStyleSheet("background-color: #10B981; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_unopt.clicked.connect(self.run_unoptimized)
        go.addWidget(self.btn_unopt)

        self.btn_opt = QPushButton("3️⃣ Lavorazione OTTIMIZZATA (Su Passate App)")
        self.btn_opt.setStyleSheet("background-color: #38BDF8; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_opt.clicked.connect(self.run_optimized)
        go.addWidget(self.btn_opt)

        left.addWidget(grp_ops)

        grp_mem = QGroupBox("3. Memoria Flash ESP32 & Wi-Fi Casa")
        gm = QVBoxLayout(grp_mem)

        self.list_flash = QListWidget()
        gm.addWidget(self.list_flash)

        self.btn_send_home = QPushButton("🏠 Rientra in Azienda (Invia Dati all'App)")
        self.btn_send_home.setStyleSheet("background-color: #F97316; color: white; font-weight: bold; padding: 9px; border: none;")
        self.btn_send_home.clicked.connect(self.transmit_to_home_app)
        gm.addWidget(self.btn_send_home)

        self.btn_clear_flash = QPushButton("🧹 Svuota Memoria Flash")
        self.btn_clear_flash.clicked.connect(self.clear_flash)
        gm.addWidget(self.btn_clear_flash)

        left.addWidget(grp_mem)
        layout.addLayout(left, 2)

        self.canvas = TractorFieldCanvas()
        self.canvas.simulation_done.connect(self.on_sim_finished)
        layout.addWidget(self.canvas, 3)

        self.cmd_listener = ESPCommandListener()
        self.cmd_listener.sync_requested.connect(self.transmit_to_home_app)
        self.cmd_listener.start()

        self.on_speed_changed(self.slider_spd.value())
        self.on_field_selected()
        self.refresh_flash_list()

    def _default_virtual_fields(self):
        def make_poly(latlon):
            return Polygon([transformer.transform(lon, lat) for lat, lon in latlon])

        f1 = make_poly([(45.4642, 9.1900), (45.4643, 9.1940), (45.4660, 9.1938), (45.4659, 9.1898)])
        f2 = make_poly([(45.4670, 9.1950), (45.4690, 9.1955), (45.4692, 9.1980), (45.4680, 9.1981)])

        return {
            "Campo Nord - Podere": {"poly": f1, "obstacles": FieldPhysics.generate_hidden_obstacles(f1), "relief": 1.35},
            "Campo Est - Le Vigne": {"poly": f2, "obstacles": FieldPhysics.generate_hidden_obstacles(f2), "relief": 1.45},
        }

    def _save_virtual_fields(self):
        out = {}
        for k, v in self.virtual_fields.items():
            out[k] = {
                "coords_utm": list(v["poly"].exterior.coords),
                "obstacles": v["obstacles"],
                "relief": v["relief"],
            }
        with open(ESP_FIELDS_FILE, "w") as f:
            json.dump(out, f, indent=2)

    def _load_virtual_fields(self):
        if not os.path.exists(ESP_FIELDS_FILE):
            fields = self._default_virtual_fields()
            self.virtual_fields = fields
            self._save_virtual_fields()
            return fields
        try:
            with open(ESP_FIELDS_FILE, "r") as f:
                raw = json.load(f)
            loaded = {}
            for k, v in raw.items():
                loaded[k] = {
                    "poly": Polygon(v["coords_utm"]),
                    "obstacles": v.get("obstacles", []),
                    "relief": v.get("relief", 1.35),
                }
            return loaded if loaded else self._default_virtual_fields()
        except Exception:
            return self._default_virtual_fields()

    def rename_selected_field(self):
        old_name = self.combo_field.currentText()
        if not old_name or old_name not in self.virtual_fields:
            return

        new_name, ok = QInputDialog.getText(self, "Rinomina Campo", "Nuovo nome del campo:", text=old_name)
        new_name = new_name.strip()
        if ok and new_name and new_name != old_name:
            if new_name in self.virtual_fields:
                QMessageBox.warning(self, "Nome già esistente", f"Esiste già un campo chiamato '{new_name}'.")
                return

            self.virtual_fields[new_name] = self.virtual_fields.pop(old_name)
            idx = self.combo_field.currentIndex()
            self.combo_field.setItemText(idx, new_name)

            for pkt in self.flash_queue:
                if pkt.get("field_name") == old_name:
                    pkt["field_name"] = new_name

            self._save_virtual_fields()
            self._save_flash()
            self.refresh_flash_list()

    def delete_selected_field(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            return

        reply = QMessageBox.question(
            self,
            "Conferma Eliminazione Campo",
            f"Sei sicuro di voler eliminare '{fname}' dalla scatola ESP32?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            del self.virtual_fields[fname]
            self.combo_field.removeItem(self.combo_field.currentIndex())
            self._save_virtual_fields()
            self.on_field_selected()

    def generate_random_field(self):
        self.random_counter += 1
        all_bounds = [v["poly"].bounds for v in self.virtual_fields.values()]
        base_x = max(b[2] for b in all_bounds) + 40.0 if all_bounds else 514800.0
        base_y = min(b[1] for b in all_bounds) + (self.random_counter % 3) * 150.0 if all_bounds else 5034600.0

        num_vertices = np.random.randint(4, 7)
        cx = base_x + np.random.uniform(70.0, 110.0)
        cy = base_y + np.random.uniform(70.0, 110.0)
        angles = np.sort(np.random.uniform(0, 2 * math.pi, num_vertices))
        pts = []
        for ang in angles:
            rad = np.random.uniform(65.0, 125.0)
            pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        pts.append(pts[0])

        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)

        new_name = f"Campo Casuale #{self.random_counter}"
        while new_name in self.virtual_fields:
            self.random_counter += 1
            new_name = f"Campo Casuale #{self.random_counter}"

        self.virtual_fields[new_name] = {
            "poly": poly,
            "obstacles": FieldPhysics.generate_hidden_obstacles(poly),
            "relief": round(float(np.random.uniform(1.1, 1.6)), 2),
        }

        self._save_virtual_fields()
        self.combo_field.addItem(new_name)
        self.combo_field.setCurrentText(new_name)

    def on_field_selected(self):
        fname = self.combo_field.currentText()
        if fname in self.virtual_fields:
            finfo = self.virtual_fields[fname]
            self.canvas.preview_field(finfo["poly"], finfo["obstacles"])
        else:
            self.canvas.preview_field(None, [])

    def on_speed_changed(self, val):
        self.canvas.set_speed(val)

    def run_perimeter(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        traj = FieldPhysics.build_perimeter_trajectory(finfo["poly"], 5.0)

        self.current_sim_payload = {
            "packet_type": "PERIMETER",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, [], "#00F0FF")

    def run_headland_classic(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        traj = FieldPhysics.build_headland_trajectory(finfo["poly"], 5.0, obstacles=obs)
        total_dist_m = float(LineString(traj).length) if len(traj) > 1 else 0.0

        self.current_sim_payload = {
            "packet_type": "HEADLAND_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": finfo["relief"],
            "distance_m": total_dist_m,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#C084FC")

    def run_unoptimized(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        traj = FieldPhysics.build_work_trajectory(finfo["poly"], 5.0, obstacles=obs)
        total_dist_m = float(LineString(traj).length) if len(traj) > 1 else 0.0

        self.current_sim_payload = {
            "packet_type": "UNOPTIMIZED_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": finfo["relief"],
            "distance_m": total_dist_m,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#10B981")

    def run_optimized(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        traj = FieldPhysics.build_work_trajectory(finfo["poly"], 5.0, obstacles=obs)
        total_dist_m = float(LineString(traj).length) if len(traj) > 1 else 0.0

        self.current_sim_payload = {
            "packet_type": "OPTIMIZED_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": finfo["relief"],
            "distance_m": total_dist_m,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#38BDF8")

    def on_sim_finished(self):
        if self.current_sim_payload:
            self.flash_queue.append(self.current_sim_payload)
            self._save_flash()
            self.refresh_flash_list()
            self.current_sim_payload = None

    def transmit_to_home_app(self):
        if not self.flash_queue:
            QMessageBox.information(self, "Memoria Vuota", "Nessun nuovo dato registrato nella scatola ESP32.")
            return

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent_count = 0
        for pkt in self.flash_queue:
            raw = json.dumps(pkt).encode("utf-8")
            sock.sendto(raw, ("127.0.0.1", APP_SYNC_PORT))
            sent_count += 1
        sock.close()

        self.flash_queue = []
        self._save_flash()
        self.refresh_flash_list()
        QMessageBox.information(
            self,
            "Trasmissione Completata",
            f"📡 {sent_count} pacchetti grezzi inviati all'App Aziendale!\nAssocia veicolo e attrezzo direttamente nell'App.",
        )

    def clear_flash(self):
        self.flash_queue = []
        self._save_flash()
        self.refresh_flash_list()

    def refresh_flash_list(self):
        self.list_flash.clear()
        for pkt in self.flash_queue:
            ptype = pkt["packet_type"]
            fname = pkt["field_name"]
            if ptype == "PERIMETER":
                self.list_flash.addItem(f"🗺️ [PERIMETRO GPS] {fname}")
            elif ptype == "HEADLAND_WORK":
                self.list_flash.addItem(f"🔄 [CAPEZZAGNA 2 GIRI + SEQUENZIALI] {fname}")
            elif ptype == "UNOPTIMIZED_WORK":
                self.list_flash.addItem(f"🚜 [TRACCIA NON OTTIMIZZATA] {fname} (+{len(pkt['obstacles'])} ostacoli + 3D)")
            else:
                self.list_flash.addItem(f"🏆 [TRACCIA OTTIMIZZATA] {fname}")

    def _save_flash(self):
        with open(ESP_FLASH_FILE, "w") as f:
            json.dump(self.flash_queue, f, indent=2)

    def _load_flash(self):
        if os.path.exists(ESP_FLASH_FILE):
            try:
                with open(ESP_FLASH_FILE, "r") as f:
                    return json.load(f)
            except Exception:
                return []
        return []

    def closeEvent(self, event):
        self._save_virtual_fields()
        self.cmd_listener.stop()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyleSheet("""
        QMainWindow, QWidget { background-color: #0A100D; color: #E5E7EB; font-family: Segoe UI, sans-serif; }
        QGroupBox { background-color: #111A15; border: 1px solid #264032; border-radius: 10px; margin-top: 10px; padding-top: 10px; font-weight: bold; color: #34D399; }
        QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
        QLineEdit, QComboBox, QListWidget { background-color: #080D0A; border: 1px solid #264032; border-radius: 6px; padding: 5px; color: white; }
        QPushButton { background-color: #1E3326; border: 1px solid #10B981; border-radius: 7px; padding: 6px; color: white; }
        QSlider::groove:horizontal { height: 6px; background: #080D0A; border-radius: 3px; border: 1px solid #264032; }
        QSlider::handle:horizontal { background: #00F0FF; width: 16px; margin: -5px 0; border-radius: 8px; }
    """)
    w = ESP32BoxWindow()
    w.show()
    sys.exit(app.exec())