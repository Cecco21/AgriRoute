import sys
import json
import socket
import os
import math
import uuid
from datetime import datetime
import numpy as np
from shapely.geometry import Polygon, LineString, MultiLineString, Point
from shapely.affinity import rotate
from shapely.ops import nearest_points, unary_union

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal, QRectF
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPolygonF, QPixmap, QIcon, QFont,
    QLinearGradient, QRadialGradient, QPainterPath, QShortcut, QKeySequence
)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QDoubleSpinBox, QSpinBox, QLineEdit, QSlider, QPushButton, QGroupBox,
    QTabWidget, QInputDialog, QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox,
    QAbstractItemView, QSplitter, QScrollArea, QFrame, QDialog, QFormLayout, QDialogButtonBox
)

SAVE_FILE = "azienda_agricola.json"
APP_SYNC_PORT = 5055      # Porta in ascolto dei pacchetti dalla ESP32
ESP_COMMAND_PORT = 5056   # Porta per inviare comando "SYNC_NOW" alla ESP32

COLOR_LEAF_GREEN = "#22C55E"
COLOR_EMERALD_NEON = "#10B981"
COLOR_FOREST_DARK = "#1E3326"
COLOR_BG_DARK = "#0A100D"
COLOR_PANEL_DARK = "#111A15"
COLOR_INPUT_DARK = "#080D0A"
COLOR_PASS_CYAN = "#00F0FF"      # Passate Andata (1a, 3a, 5a...)
COLOR_PASS_GOLD = "#FACC15"      # Passate Ritorno (...6a, 4a, 2a)
COLOR_PASS_MINT = "#34D399"
COLOR_ESP_ORANGE = "#F97316"

TOOL_CATEGORIES = [
    "Irrorazione / Diserbo",
    "Diserbo Meccanico",
    "Lavorazione Terreno",
    "Semina"
]


class AssignMachineryDialog(QDialog):
    """Finestra che compare allo scarico dati ESP32 per associare veicolo, attrezzo e lavorazione."""
    def __init__(self, pkt, tractors_db, tools_db, default_tractor=None, default_tool=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📥 Dati Ricevuti da Scatola ESP32 — Associa Mezzi")
        self.setMinimumWidth(460)

        ptype = pkt.get("packet_type")
        fname = pkt.get("field_name", "Campo")
        ts = pkt.get("timestamp", "-")

        if ptype == "OPTIMIZED_WORK_3D":
            trace_desc = "Giro 3: Lavorazione Ottimizzata 3D (Ostacoli + Pendenze)"
            default_work = "Giro 3 - Lavorazione Ottimizzata 3D"
        elif ptype == "FIRST_WORK_SURVEY":
            trace_desc = "Giro 2: Lavorazione Ottimizzata Base + Rilievo Ostacoli/Pendenze"
            default_work = "Giro 2 - Lavorazione Base + Rilievo"
        elif ptype == "HEADLAND_WORK":
            trace_desc = "Riferimento Classico (2 Giri Capezzagna + Sequenziali)"
            default_work = "Lavorazione Classica Capezzagna"
        else:
            trace_desc = "Lavorazione Registrata"
            default_work = "Lavorazione"

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl_info = QLabel(
            f"<b>Campo rilevato:</b> {fname}<br>"
            f"<b>Fase rilevamento ESP32:</b> {trace_desc}<br>"
            f"<b>Data/Ora registrazione:</b> {ts}<br><br>"
            "Seleziona il trattore e l'attrezzo usati in campo per calcolare distanza, svolte, dislivello e consumi:"
        )
        lbl_info.setWordWrap(True)
        lbl_info.setStyleSheet(
            f"color: #E5E7EB; background-color: {COLOR_PANEL_DARK}; padding: 10px; "
            f"border-radius: 6px; border: 1px solid #263D30;"
        )
        layout.addWidget(lbl_info)

        form = QFormLayout()
        self.input_work = QLineEdit(default_work)
        form.addRow("Nome Lavorazione:", self.input_work)

        self.combo_trac = QComboBox()
        for t_name, t_info in tractors_db.items():
            self.combo_trac.addItem(f"{t_name} ({t_info['consumption_lh']} L/h)", t_name)
        if default_tractor:
            idx = self.combo_trac.findData(default_tractor)
            if idx >= 0:
                self.combo_trac.setCurrentIndex(idx)
        form.addRow("Trattore Utilizzato:", self.combo_trac)

        self.combo_tool = QComboBox()
        for tool_name, tool_info in tools_db.items():
            self.combo_tool.addItem(f"{tool_name} ({tool_info['width']} m)", tool_name)
        if default_tool:
            idx = self.combo_tool.findData(default_tool)
            if idx >= 0:
                self.combo_tool.setCurrentIndex(idx)
        form.addRow("Attrezzo Collegato:", self.combo_tool)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("✅ Conferma e Aggiorna Campo")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setStyleSheet(
            f"background-color: {COLOR_EMERALD_NEON}; color: #05100A; font-weight: bold; padding: 8px 14px;"
        )
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def get_values(self):
        return (
            self.input_work.text().strip() or "Lavorazione",
            self.combo_trac.currentData(),
            self.combo_tool.currentData(),
        )


class ESP32ReceiverThread(QThread):
    """Riceve in tempo reale i pacchetti inviati dalla scatola ESP32 via Wi-Fi locale."""
    packet_received = pyqtSignal(dict)

    def __init__(self, port=APP_SYNC_PORT):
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
                data, _ = sock.recvfrom(16384)
                pkt = json.loads(data.decode("utf-8"))
                self.packet_received.emit(pkt)
            except socket.timeout:
                pass
            except Exception:
                pass
        sock.close()

    def stop(self):
        self.running = False
        self.wait()


class SyncSpinnerOverlay(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.angle = 0
        self.status_text = "Ricerca Scatola ESP32..."
        self.sub_text = "In attesa di pacchetti Wi-Fi..."
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._rotate)
        self.hide()

    def start(self, text, sub):
        self.status_text = text
        self.sub_text = sub
        self.angle = 0
        self.show()
        self.raise_()
        self.timer.start(25)

    def stop(self):
        self.timer.stop()
        self.hide()

    def _rotate(self):
        self.angle = (self.angle + 12) % 360
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box_w = min(350, self.width() - 30)
        box_h = 86
        bx = max(15, self.width() - box_w - 15)
        by = max(15, self.height() - box_h - 15)
        rect = QRectF(bx, by, box_w, box_h)

        painter.setBrush(QBrush(QColor(10, 18, 14, 240)))
        painter.setPen(QPen(QColor(COLOR_PASS_CYAN), 2))
        painter.drawRoundedRect(rect, 12, 12)

        cx, cy = bx + 44, by + box_h / 2.0
        r = 18
        srect = QRectF(cx - r, cy - r, r * 2, r * 2)
        painter.setPen(QPen(QColor(38, 61, 48, 140), 4))
        painter.drawEllipse(srect)
        painter.setPen(QPen(QColor(COLOR_PASS_CYAN), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawArc(srect, -self.angle * 16, 110 * 16)

        painter.setPen(QPen(QColor("#FFFFFF")))
        painter.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        painter.drawText(
            QRectF(bx + 76, by + 12, box_w - 86, 24),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self.status_text,
        )

        painter.setPen(QPen(QColor(COLOR_PASS_MINT)))
        painter.setFont(QFont("Segoe UI", 9))
        painter.drawText(
            QRectF(bx + 76, by + 38, box_w - 86, 38),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
            self.sub_text,
        )


class RouteAdvisorEngine:
    @staticmethod
    def get_elevation(x, y, relief_scale=0.0):
        if relief_scale <= 0.01:
            return 0.0
        z = (
            12.0 * math.sin(x * 0.008) * math.cos(y * 0.008)
            + 6.5 * math.sin((x + y) * 0.015)
            + 3.0 * math.cos(x * 0.025 - y * 0.02)
        )
        return (z + 18.0) * relief_scale

    @staticmethod
    def analyze_trajectory_kinematics(pts_xy, relief_scale=0.0):
        if len(pts_xy) < 2:
            return 0.0, 0.0, 0, 0.0

        dist_m = 0.0
        climb_m = 0.0
        turns_count = 0
        total_turn_deg = 0.0

        sampled = [pts_xy[0]]
        acc = 0.0
        for i in range(1, len(pts_xy)):
            d = math.hypot(pts_xy[i][0] - pts_xy[i - 1][0], pts_xy[i][1] - pts_xy[i - 1][1])
            dist_m += d
            acc += d
            if acc >= 2.5 or i == len(pts_xy) - 1:
                sampled.append(pts_xy[i])
                acc = 0.0

        if relief_scale > 0.01:
            prev_z = RouteAdvisorEngine.get_elevation(pts_xy[0][0], pts_xy[0][1], relief_scale)
            for p in pts_xy[1:]:
                z = RouteAdvisorEngine.get_elevation(p[0], p[1], relief_scale)
                if z > prev_z:
                    climb_m += (z - prev_z)
                prev_z = z

        in_turn = False
        for i in range(1, len(sampled) - 1):
            v1x = sampled[i][0] - sampled[i - 1][0]
            v1y = sampled[i][1] - sampled[i - 1][1]
            v2x = sampled[i + 1][0] - sampled[i][0]
            v2y = sampled[i + 1][1] - sampled[i][1]
            n1 = math.hypot(v1x, v1y)
            n2 = math.hypot(v2x, v2y)
            if n1 > 0.1 and n2 > 0.1:
                dot = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (n1 * n2)))
                ang_deg = math.degrees(math.acos(dot))
                if ang_deg > 18.0:
                    total_turn_deg += ang_deg
                if ang_deg > 38.0:
                    if not in_turn:
                        turns_count += 1
                        in_turn = True
                else:
                    in_turn = False

        return round(dist_m, 1), round(climb_m, 1), turns_count, round(total_turn_deg, 1)

    @staticmethod
    def compute_fuel_consumption(dist_m, cons_lh, climb_m=0.0, turns_count=0, turn_angle_deg=0.0, mode_type="OPTIMIZED_WORK_3D"):
        if dist_m <= 0.0:
            return 0.0

        # Parametri calibrati per risparmi realistici (~8-14% ottimizzata vs classica)
        if mode_type == "OPTIMIZED_WORK_3D":
            avg_speed_kmh = 8.2
            sec_per_turn = 7.0
            deg_factor = 0.030
        elif mode_type == "FIRST_WORK_SURVEY":
            avg_speed_kmh = 7.9
            sec_per_turn = 9.0
            deg_factor = 0.042
        else:  # HEADLAND_WORK (Classica)
            avg_speed_kmh = 7.8
            sec_per_turn = 10.5
            deg_factor = 0.050

        work_hours = (dist_m / 1000.0) / avg_speed_kmh
        turn_hours = ((turns_count * sec_per_turn) + (turn_angle_deg * deg_factor)) / 3600.0
        total_hours = work_hours + turn_hours

        slope_ratio = climb_m / max(dist_m, 1.0)
        slope_multiplier = 1.0 + (slope_ratio * 2.4)

        return round(total_hours * cons_lh * slope_multiplier, 1)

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
    def _build_safe_no_go_zone(inner_poly, working_width, obstacles):
        if not obstacles:
            return None, inner_poly
        discs = [Point(o["x"], o["y"]).buffer(o["radius"] + (working_width / 2.0) + 1.2) for o in obstacles]
        no_go_union = unary_union(discs)
        free_area = inner_poly.difference(no_go_union)
        if free_area.is_empty or free_area.area < 10.0:
            free_area = inner_poly
        return no_go_union, free_area

    @staticmethod
    def _project_outside_obstacles(pt_xy, inner_poly, free_area):
        p_chk = Point(float(pt_xy[0]), float(pt_xy[1]))
        if not free_area.covers(p_chk):
            _, snapped = nearest_points(p_chk, free_area)
            p_chk = snapped
        if not inner_poly.covers(p_chk):
            _, snapped = nearest_points(p_chk, inner_poly)
            p_chk = snapped
        return np.array([float(p_chk.x), float(p_chk.y)], dtype=float)

    @staticmethod
    def _connect_segments_along_boundary(waypoints, safe_poly, free_area):
        if not waypoints:
            return []
        ring = safe_poly.exterior
        ring_len = ring.length
        dense_pts = [waypoints[0]]

        for i in range(len(waypoints) - 1):
            p1, p2 = waypoints[i], waypoints[i + 1]
            seg = LineString([p1, p2])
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
                    adj = RouteAdvisorEngine._project_outside_obstacles((ap.x, ap.y), safe_poly, free_area)
                    dense_pts.append((float(adj[0]), float(adj[1])))
            else:
                dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                steps = max(int(dist / 0.8), 2)
                for t in np.linspace(0.0, 1.0, steps)[1:]:
                    px = (1.0 - t) * p1[0] + t * p2[0]
                    py = (1.0 - t) * p1[1] + t * p2[1]
                    adj = RouteAdvisorEngine._project_outside_obstacles((px, py), safe_poly, free_area)
                    dense_pts.append((float(adj[0]), float(adj[1])))
        return dense_pts

    @staticmethod
    def _evaluate_angle_rows(inner_poly, working_width, angle_rad):
        centroid = inner_poly.centroid
        rotated_poly = rotate(inner_poly, -angle_rad, use_radians=True, origin=centroid)
        if rotated_poly.is_empty:
            return []

        minx, miny, maxx, maxy = rotated_poly.bounds
        y_coords = np.arange(miny + working_width * 0.25, maxy, working_width)
        if len(y_coords) == 0:
            y_coords = np.array([(miny + maxy) / 2.0])

        swaths_by_row = []
        for y in y_coords:
            inter = rotated_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
            row_lines = []
            if isinstance(inter, LineString) and not inter.is_empty:
                row_lines.append(rotate(inter, angle_rad, use_radians=True, origin=centroid))
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    if not g.is_empty and g.length > 0.5:
                        row_lines.append(rotate(g, angle_rad, use_radians=True, origin=centroid))
            if row_lines:
                swaths_by_row.append(row_lines)
        return swaths_by_row

    @staticmethod
    def _build_paths_for_angle(inner_poly, free_area, working_width, angle_rad, relief_scale):
        swaths_by_row = RouteAdvisorEngine._evaluate_angle_rows(inner_poly, working_width, angle_rad)
        if not swaths_by_row:
            return [], [], 0.0, 0.0, 0, 0.0

        outbound_rows = swaths_by_row[0::2]
        return_rows = swaths_by_row[1::2][::-1]
        tagged_rows = [(r, "OUT") for r in outbound_rows] + [(r, "RET") for r in return_rows]

        ordered_swaths = []
        last_pt = None

        for row_lines, direction_tag in tagged_rows:
            if last_pt is not None:
                start_first = np.array(row_lines[0].coords[0])
                end_last = np.array(row_lines[-1].coords[-1])
                if np.linalg.norm(end_last - last_pt) < np.linalg.norm(start_first - last_pt):
                    row_lines = [LineString(list(seg.coords)[::-1]) for seg in reversed(row_lines)]

            for seg in row_lines:
                c = list(seg.coords)
                ordered_swaths.append((c, direction_tag))
                last_pt = np.array(c[-1])

        advised_paths = []
        trajectory = []
        full_chain_xy = []
        prev_end_xy = None

        for coords, direction_tag in ordered_swaths:
            if len(coords) < 2:
                continue

            swath_wps = []
            for x, y in coords:
                adj = RouteAdvisorEngine._project_outside_obstacles((x, y), inner_poly, free_area)
                swath_wps.append((float(adj[0]), float(adj[1])))

            if prev_end_xy is not None:
                turn_xy = RouteAdvisorEngine._connect_segments_along_boundary(
                    [prev_end_xy, swath_wps[0]], inner_poly, free_area
                )
                turn_3d = []
                for tx, ty in turn_xy:
                    tz = RouteAdvisorEngine.get_elevation(tx, ty, relief_scale)
                    turn_3d.append((tx, ty, float(tz)))
                    trajectory.append(np.array([tx, ty, float(tz)]))
                full_chain_xy.extend(turn_xy[1:])
                if len(turn_3d) >= 2:
                    advised_paths.append((turn_3d, direction_tag))

            swath_dense_xy = RouteAdvisorEngine._connect_segments_along_boundary(swath_wps, inner_poly, free_area)
            path_3d = []
            for sx, sy in swath_dense_xy:
                sz = RouteAdvisorEngine.get_elevation(sx, sy, relief_scale)
                path_3d.append((sx, sy, float(sz)))
                trajectory.append(np.array([sx, sy, float(sz)]))

            if not full_chain_xy:
                full_chain_xy.extend(swath_dense_xy)
            else:
                full_chain_xy.extend(swath_dense_xy[1:])

            if len(path_3d) >= 2:
                advised_paths.append((path_3d, direction_tag))

            prev_end_xy = swath_dense_xy[-1]

        total_m, total_climb, turns_cnt, turn_deg = RouteAdvisorEngine.analyze_trajectory_kinematics(
            full_chain_xy, relief_scale=relief_scale
        )
        return advised_paths, trajectory, total_m, total_climb, turns_cnt, turn_deg

    @staticmethod
    def compute_advised_passes(field_poly, working_width, obstacles=None, relief_scale=0.0):
        if field_poly.is_empty:
            return [], [], 0.0, 0.0, 0, 0.0

        inner_poly = RouteAdvisorEngine._get_safe_inner_poly(field_poly, (working_width / 2.0) + 2.5)
        has_obstacles = bool(obstacles and len(obstacles) > 0)
        has_relief = relief_scale > 0.01

        _, free_area = RouteAdvisorEngine._build_safe_no_go_zone(
            inner_poly, working_width, obstacles if has_obstacles else None
        )

        min_rect = inner_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        if len(rect_coords) < 5:
            return [], [], 0.0, 0.0, 0, 0.0

        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        base_angle_rad = float(np.arctan2(longest_vec[1], longest_vec[0]))

        if not has_obstacles and not has_relief:
            return RouteAdvisorEngine._build_paths_for_angle(
                inner_poly, inner_poly, working_width, base_angle_rad, 0.0
            )

        best_fuel_metric = float("inf")
        best_res = ([], [], 0.0, 0.0, 0, 0.0)

        for deg_off in range(-45, 50, 15):
            cand_ang = base_angle_rad + math.radians(deg_off)
            res = RouteAdvisorEngine._build_paths_for_angle(
                inner_poly, free_area, working_width, cand_ang, relief_scale
            )
            _, _, d_m, c_m, t_cnt, t_deg = res
            if d_m <= 0.0:
                continue
            fuel_metric = RouteAdvisorEngine.compute_fuel_consumption(
                d_m, 18.0, climb_m=c_m, turns_count=t_cnt, turn_angle_deg=t_deg, mode_type="OPTIMIZED_WORK_3D"
            )
            if fuel_metric < best_fuel_metric:
                best_fuel_metric = fuel_metric
                best_res = res

        return best_res

    @staticmethod
    def compute_giro2_base_kinematics(field_poly, working_width, obstacles=None, relief_scale=0.0):
        """Giro 2 (Ottimizzata Base): orientamento base senza ottimizzazione preventiva 3D."""
        _, _, base_m, base_climb, base_turns, base_deg = RouteAdvisorEngine.compute_advised_passes(
            field_poly, working_width, obstacles=None, relief_scale=relief_scale
        )
        n_obs = len(obstacles) if obstacles else 0
        if n_obs > 0:
            obs_detour_m = sum(math.pi * (o.get("radius", 2.0) + working_width * 0.5) * 1.4 for o in obstacles)
            base_m = round(base_m + obs_detour_m, 1)
            base_turns += n_obs * 2
            base_deg = round(base_deg + (n_obs * 145.0), 1)
            if relief_scale > 0.01:
                base_climb = round(base_climb * 1.07, 1)
        elif relief_scale > 0.01:
            base_m = round(base_m * 1.015, 1)
            base_climb = round(base_climb * 1.06, 1)
            base_turns += 2
        return base_m, base_climb, base_turns, base_deg

    @staticmethod
    def compute_classic_kinematics(field_poly, working_width, obstacles=None, relief_scale=0.0):
        safe_poly = RouteAdvisorEngine._get_safe_inner_poly(field_poly, (working_width / 2.0) + 2.5)
        _, free_area = RouteAdvisorEngine._build_safe_no_go_zone(safe_poly, working_width, obstacles)
        dense_pts = []

        for ring_idx in range(2):
            ring_poly = field_poly.buffer(-working_width * (ring_idx + 0.5) - 2.5)
            if ring_poly.is_empty:
                continue
            polys = [ring_poly] if isinstance(ring_poly, Polygon) else list(ring_poly.geoms)
            for p in polys:
                if isinstance(p, Polygon) and not p.is_empty:
                    ring_wps = []
                    for x, y in p.exterior.coords:
                        pt = RouteAdvisorEngine._project_outside_obstacles((x, y), safe_poly, free_area)
                        ring_wps.append((float(pt[0]), float(pt[1])))
                    if ring_wps:
                        if dense_pts:
                            bridge = RouteAdvisorEngine._connect_segments_along_boundary(
                                [dense_pts[-1], ring_wps[0]], safe_poly, free_area
                            )
                            dense_pts.extend(bridge[1:])
                        seg_pts = RouteAdvisorEngine._connect_segments_along_boundary(ring_wps, safe_poly, free_area)
                        dense_pts.extend(seg_pts[1:] if dense_pts else seg_pts)

        inner_poly = field_poly.buffer(-working_width * 2.0 - 2.5)
        if not inner_poly.is_empty:
            if not isinstance(inner_poly, Polygon):
                inner_poly = max(inner_poly.geoms, key=lambda g: g.area)
            centroid = inner_poly.centroid
            min_rect = inner_poly.minimum_rotated_rectangle
            rect_coords = list(min_rect.exterior.coords)
            if len(rect_coords) >= 5:
                edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
                longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
                angle_rad = np.arctan2(longest_vec[1], longest_vec[0])

                rot_poly = rotate(inner_poly, -angle_rad, use_radians=True, origin=centroid)
                minx, miny, maxx, maxy = rot_poly.bounds
                y_coords = np.arange(miny + working_width * 0.25, maxy, working_width)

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
                inner_wps = []
                last_pt = None

                for i, line in enumerate(swaths):
                    c = list(line.coords)
                    if last_pt is not None:
                        d_start = math.hypot(c[0][0] - last_pt[0], c[0][1] - last_pt[1])
                        d_end = math.hypot(c[-1][0] - last_pt[0], c[-1][1] - last_pt[1])
                        ordered_c = c[::-1] if d_end < d_start else c
                    else:
                        ordered_c = c[::-1] if i % 2 == 1 else c

                    for x, y in ordered_c:
                        pt = RouteAdvisorEngine._project_outside_obstacles((x, y), inner_poly, free_area)
                        inner_wps.append((float(pt[0]), float(pt[1])))
                        last_pt = pt

                if inner_wps:
                    if dense_pts:
                        entry_bridge = RouteAdvisorEngine._connect_segments_along_boundary(
                            [dense_pts[-1], inner_wps[0]], inner_poly, free_area
                        )
                        dense_pts.extend(entry_bridge[1:])
                    inner_dense = RouteAdvisorEngine._connect_segments_along_boundary(inner_wps, inner_poly, free_area)
                    dense_pts.extend(inner_dense[1:] if dense_pts else inner_dense)

        if len(dense_pts) < 2:
            return 0.0, 0.0, 0, 0.0

        return RouteAdvisorEngine.analyze_trajectory_kinematics(dense_pts, relief_scale=relief_scale)


class MapCanvas(QWidget):
    """Canvas 2D/3D originale senza caching pesante, con passate coperte colorate di rosso."""
    def __init__(self, is_global_view=False, parent=None):
        super().__init__(parent)
        self.is_global_view = is_global_view
        self.all_fields = {}
        self.active_field_name = None
        self.advised_paths = []
        self.trajectory = []
        self.working_width = 6.0
        self.tool_category = "Lavorazione Terreno"
        self.tilt_deg = 0.0 if is_global_view else 46.0
        self.yaw_deg = 0.0 if is_global_view else -22.0
        self.relief_scale = 0.0

        self.zoom_factor = 1.0
        self.pan_offset = QPointF(0.0, 0.0)
        self._panning = False
        self._last_pan_pos = QPointF(0.0, 0.0)
        self.setCursor(Qt.CursorShape.OpenHandCursor)

        self.current_step = 0
        self.covered_polygons = []
        self.step_increment = 15
        self.speed_ms = 16
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.advance_preview)

    def reset_zoom_pan(self):
        self.zoom_factor = 1.0
        self.pan_offset = QPointF(0.0, 0.0)
        self.update()

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.15 if delta > 0 else (1.0 / 1.15)
        new_zoom = max(0.25, min(12.0, self.zoom_factor * factor))
        actual_factor = new_zoom / self.zoom_factor

        center = QPointF(
            self.width() / 2.0,
            self.height() / 2.0 + (28.0 if (not self.is_global_view and self.tilt_deg > 10) else 0.0),
        )
        mouse_rel = event.position() - center - self.pan_offset
        self.pan_offset -= mouse_rel * (actual_factor - 1.0)
        self.zoom_factor = new_zoom
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._panning = True
            self._last_pan_pos = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._panning:
            delta = event.position() - self._last_pan_pos
            self._last_pan_pos = event.position()
            self.pan_offset += delta
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._panning:
            self._panning = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_zoom_pan()
        super().mouseDoubleClickEvent(event)

    def set_camera_angles(self, tilt, yaw):
        if not self.is_global_view:
            self.tilt_deg = tilt
            self.yaw_deg = yaw
            self.update()

    def set_speed(self, speed_val):
        if speed_val <= 10:
            self.speed_ms = max(25, 130 - speed_val * 10)
            self.step_increment = 1
        elif speed_val <= 30:
            self.speed_ms = 16
            self.step_increment = max(2, int((speed_val - 10) * 1.4))
        else:
            self.speed_ms = 16
            self.step_increment = int(28 + (speed_val - 30) * 3.0)

        if self.timer.isActive():
            self.timer.setInterval(self.speed_ms)

    def update_view(self, all_fields, active_name, advised_paths, trajectory, width, relief, tool_category="Lavorazione Terreno"):
        field_changed = (active_name != self.active_field_name)
        self.all_fields = all_fields
        self.active_field_name = active_name
        self.advised_paths = advised_paths
        self.trajectory = trajectory
        self.working_width = width
        self.tool_category = tool_category
        self.relief_scale = 0.0 if self.is_global_view else relief
        self.current_step = 0
        self.covered_polygons = []
        self.timer.stop()
        if field_changed and not self.is_global_view:
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0.0, 0.0)
        self.update()

    def start_preview_animation(self):
        if not self.is_global_view and len(self.trajectory) > 1:
            self.current_step = 0
            self.covered_polygons = []
            self.timer.start(self.speed_ms)

    def advance_preview(self):
        if self.current_step < len(self.trajectory) - 1:
            next_step = min(self.current_step + self.step_increment, len(self.trajectory) - 1)
            hw = self.working_width / 2.0

            for s in range(self.current_step, next_step):
                p1, p2 = self.trajectory[s][:2], self.trajectory[s + 1][:2]
                vec = p2 - p1
                dist = np.linalg.norm(vec)
                if dist > 1e-6:
                    norm = vec / dist
                    perp = np.array([-norm[1], norm[0]])
                    l1 = p1 + perp * hw
                    r1 = p1 - perp * hw
                    l2 = p2 + perp * hw
                    r2 = p2 - perp * hw
                    band_3d = [
                        (l1[0], l1[1], RouteAdvisorEngine.get_elevation(l1[0], l1[1], self.relief_scale)),
                        (r1[0], r1[1], RouteAdvisorEngine.get_elevation(r1[0], r1[1], self.relief_scale)),
                        (r2[0], r2[1], RouteAdvisorEngine.get_elevation(r2[0], r2[1], self.relief_scale)),
                        (l2[0], l2[1], RouteAdvisorEngine.get_elevation(l2[0], l2[1], self.relief_scale)),
                    ]
                    self.covered_polygons.append(band_3d)

            self.current_step = next_step
            self.update()
        else:
            self.timer.stop()

    def _draw_compass_rose(self, painter):
        cx = self.width() - 42
        cy = 42
        r = 24

        painter.setBrush(QBrush(QColor(12, 20, 16, 210)))
        painter.setPen(QPen(QColor("#2D4A3A"), 1.5))
        painter.drawEllipse(QPointF(cx, cy), r, r)

        yaw_r = math.radians(-self.yaw_deg if not self.is_global_view else 0.0)
        nx = cx + math.sin(yaw_r) * (r - 6)
        ny = cy - math.cos(yaw_r) * (r - 6)
        sx = cx - math.sin(yaw_r) * (r - 6)
        sy = cy + math.cos(yaw_r) * (r - 6)

        painter.setPen(QPen(QColor("#EF4444"), 2.5))
        painter.drawLine(QPointF(cx, cy), QPointF(nx, ny))
        painter.setPen(QPen(QColor("#9CA3AF"), 1.5))
        painter.drawLine(QPointF(cx, cy), QPointF(sx, sy))

        painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(int(cx - 4), int(cy - r - 4), "N")

    def _draw_tractor_sprite(self, painter, pos_scr, angle_deg, boom_left_scr, boom_right_scr):
        painter.setPen(QPen(QColor("#0F172A"), 5.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(boom_left_scr, boom_right_scr)
        painter.setPen(QPen(QColor("#EF4444"), 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(boom_left_scr, boom_right_scr)

        painter.save()
        painter.translate(pos_scr)
        painter.rotate(angle_deg)

        painter.setBrush(QBrush(QColor(0, 0, 0, 110)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(-15, -10, 32, 22), 5, 5)

        painter.setBrush(QBrush(QColor("#111827")))
        painter.setPen(QPen(QColor("#374151"), 1))
        painter.drawRoundedRect(QRectF(-12, -13, 11, 5), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(-12, 8, 11, 5), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(5, -11, 8, 4), 1.2, 1.2)
        painter.drawRoundedRect(QRectF(5, 7, 8, 4), 1.2, 1.2)

        painter.setBrush(QBrush(QColor("#DC2626")))
        painter.setPen(QPen(QColor("#991B1B"), 1.2))
        painter.drawRoundedRect(QRectF(-2, -6, 17, 12), 3, 3)

        painter.setBrush(QBrush(QColor("#1F2937")))
        painter.drawRect(QRectF(13, -4.5, 2.5, 9))
        painter.setBrush(QBrush(QColor("#E0F2FE")))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(15.5, -3.5), 1.5, 1.5)
        painter.drawEllipse(QPointF(15.5, 3.5), 1.5, 1.5)

        painter.setBrush(QBrush(QColor("#1E293B")))
        painter.setPen(QPen(QColor("#94A3B8"), 1))
        painter.drawRoundedRect(QRectF(-11, -7.5, 11, 15), 2.5, 2.5)
        painter.setBrush(QBrush(QColor("#B91C1C")))
        painter.drawRoundedRect(QRectF(-9.5, -6, 8, 12), 2, 2)

        painter.setBrush(QBrush(QColor("#EF4444")))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(-5.5, 0), 2.2, 2.2)

        painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        bg_grad = QRadialGradient(self.width() / 2.0, self.height() / 2.0, max(self.width(), self.height()) * 0.7)
        bg_grad.setColorAt(0.0, QColor("#121D16"))
        bg_grad.setColorAt(1.0, QColor("#080E0B"))
        painter.fillRect(self.rect(), QBrush(bg_grad))

        if not self.all_fields:
            painter.setPen(QColor("#9CA3AF"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Nessun campo in memoria.\nAvvia 'scatola5.py', esegui Giro 1 (Perimetro) e premi 'Rientra in Azienda'!",
            )
            return

        if self.is_global_view:
            target_polys = [f["poly"] for f in self.all_fields.values()]
        else:
            if self.active_field_name not in self.all_fields:
                return
            target_polys = [self.all_fields[self.active_field_name]["poly"]]

        all_x, all_y = [], []
        for poly in target_polys:
            minx, miny, maxx, maxy = poly.bounds
            all_x.extend([minx, maxx])
            all_y.extend([miny, maxy])

        cx_w = (min(all_x) + max(all_x)) / 2.0
        cy_w = (min(all_y) + max(all_y)) / 2.0
        span = max(max(all_x) - min(all_x), max(all_y) - min(all_y), 1.0)
        base_scale = ((min(self.width(), self.height()) * 0.72) / span) * self.zoom_factor

        yaw_r = math.radians(self.yaw_deg)
        tilt_r = math.radians(self.tilt_deg)
        cos_y, sin_y = math.cos(yaw_r), math.sin(yaw_r)
        cos_t, sin_t = math.cos(tilt_r), math.sin(tilt_r)
        cx_s = (self.width() / 2.0) + self.pan_offset.x()
        cy_s = (self.height() / 2.0) + (28 if (not self.is_global_view and self.tilt_deg > 10) else 0) + self.pan_offset.y()

        def proj(x, y, z=0.0):
            if self.is_global_view:
                return QPointF(cx_s + (x - cx_w) * base_scale, cy_s - (y - cy_w) * base_scale)
            dx, dy = x - cx_w, y - cy_w
            rx = dx * cos_y - dy * sin_y
            ry = dx * sin_y + dy * cos_y
            return QPointF(cx_s + rx * base_scale, cy_s - (ry * cos_t + z * sin_t * 1.8) * base_scale)

        painter.setPen(QPen(QColor(34, 197, 94, 32), 1))
        grid_span = span * max(1.2, 1.5 / max(self.zoom_factor, 0.25))
        gx_vals = np.linspace(cx_w - grid_span, cx_w + grid_span, 18)
        gy_vals = np.linspace(cy_w - grid_span, cy_w + grid_span, 18)
        for gx in gx_vals:
            pts_g = [proj(gx, gy, 0.0) for gy in gy_vals]
            for i in range(len(pts_g) - 1):
                painter.drawLine(pts_g[i], pts_g[i + 1])
        for gy in gy_vals:
            pts_g = [proj(gx, gy, 0.0) for gx in gx_vals]
            for i in range(len(pts_g) - 1):
                painter.drawLine(pts_g[i], pts_g[i + 1])

        active_clip_path = None
        for name, f_data in self.all_fields.items():
            if not self.is_global_view and name != self.active_field_name:
                continue
            f_rel = 0.0 if self.is_global_view else f_data.get("relief", 0.0)
            poly = f_data["poly"]
            is_act = (name == self.active_field_name)
            pts_3d = [proj(x, y, RouteAdvisorEngine.get_elevation(x, y, f_rel)) for x, y in poly.exterior.coords]

            if not self.is_global_view and self.tilt_deg > 10 and f_rel > 0.05:
                base_pts = [proj(x, y, RouteAdvisorEngine.get_elevation(x, y, f_rel) - 4.5) for x, y in poly.exterior.coords]
                painter.setBrush(QBrush(QColor("#171412")))
                painter.setPen(QPen(QColor("#2E2723"), 1))
                for i in range(len(pts_3d) - 1):
                    painter.drawPolygon(QPolygonF([pts_3d[i], pts_3d[i + 1], base_pts[i + 1], base_pts[i]]))

            poly_q = QPolygonF(pts_3d)
            grad_field = QLinearGradient(poly_q.boundingRect().topLeft(), poly_q.boundingRect().bottomRight())
            if is_act:
                grad_field.setColorAt(0.0, QColor("#29472B"))
                grad_field.setColorAt(0.5, QColor("#335733"))
                grad_field.setColorAt(1.0, QColor("#223B24"))
            else:
                grad_field.setColorAt(0.0, QColor("#1E3322"))
                grad_field.setColorAt(1.0, QColor("#18291B"))

            painter.setBrush(QBrush(grad_field))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawPolygon(poly_q)

            clip_p = QPainterPath()
            clip_p.addPolygon(poly_q)
            if is_act:
                active_clip_path = clip_p

            painter.save()
            painter.setClipPath(clip_p)
            painter.setPen(QPen(QColor(134, 239, 172, 22), 1))
            brect = poly_q.boundingRect()
            for sy in np.arange(brect.top(), brect.bottom(), 5.0):
                painter.drawLine(QPointF(brect.left(), sy), QPointF(brect.right(), sy))
            painter.restore()

            border_color = QColor(COLOR_PASS_CYAN if is_act else COLOR_LEAF_GREEN)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 65), 6.0))
            painter.drawPolygon(poly_q)

            painter.setPen(QPen(border_color, 2.2 if is_act else 1.5))
            painter.drawPolygon(poly_q)

            for vpt in pts_3d[:-1]:
                painter.setBrush(QBrush(QColor("#0A100D")))
                painter.setPen(QPen(border_color, 1.8))
                painter.drawEllipse(vpt, 3.8, 3.8)

            zc = RouteAdvisorEngine.get_elevation(poly.centroid.x, poly.centroid.y, f_rel)
            pc = proj(poly.centroid.x, poly.centroid.y, zc + (4.5 if not self.is_global_view else 0.0))
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.drawText(int(pc.x() - 60), int(pc.y() - 4), name)
            if self.is_global_view:
                n_obs = len(f_data.get("obstacles", []))
                st_txt = f"Ottimizzato 3D ({n_obs} ostacoli)" if (n_obs > 0 or f_data.get("relief", 0.0) > 0.01) else "Solo perimetro (Giro 1)"
                painter.setFont(QFont("Segoe UI", 8))
                painter.setPen(QPen(QColor(COLOR_PASS_CYAN if n_obs > 0 else COLOR_PASS_MINT)))
                painter.drawText(int(pc.x() - 60), int(pc.y() + 12), f"{f_data['poly'].area / 10000.0:.2f} ha • {st_txt}")

        if not self.is_global_view and active_clip_path is not None:
            painter.save()
            painter.setClipPath(active_clip_path)

            if self.advised_paths:
                has_survey = bool(self.all_fields.get(self.active_field_name, {}).get("obstacles")) or (
                    self.all_fields.get(self.active_field_name, {}).get("relief", 0.0) > 0.01
                )
                line_style = Qt.PenStyle.SolidLine if has_survey else Qt.PenStyle.DashLine
                for path_3d, dir_tag in self.advised_paths:
                    if len(path_3d) > 1:
                        lc = QColor(COLOR_PASS_CYAN if dir_tag == "OUT" else COLOR_PASS_GOLD)
                        p2d = [proj(px, py, pz) for px, py, pz in path_3d]
                        painter.setPen(QPen(QColor(lc.red(), lc.green(), lc.blue(), 45), 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                        for i in range(len(p2d) - 1):
                            painter.drawLine(p2d[i], p2d[i + 1])
                        painter.setPen(QPen(lc, 2.2, line_style, Qt.PenCapStyle.RoundCap))
                        for i in range(len(p2d) - 1):
                            painter.drawLine(p2d[i], p2d[i + 1])

            if self.covered_polygons:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(QColor(239, 68, 68, 135)))
                for band_3d in self.covered_polygons:
                    painter.drawPolygon(QPolygonF([proj(bx, by, bz) for bx, by, bz in band_3d]))

            painter.restore()

        for name, f_data in self.all_fields.items():
            if not self.is_global_view and name != self.active_field_name:
                continue
            f_rel = 0.0 if self.is_global_view else f_data.get("relief", 0.0)
            for obs in f_data.get("obstacles", []):
                ox, oy, r = obs["x"], obs["y"], obs["radius"]
                oz = RouteAdvisorEngine.get_elevation(ox, oy, f_rel)
                sh_pts = [proj(ox + r * math.cos(a), oy + r * math.sin(a), oz) for a in np.linspace(0, 2 * math.pi, 18)]
                painter.setBrush(QBrush(QColor(239, 68, 68, 85)))
                painter.setPen(QPen(QColor("#F87171"), 1.5, Qt.PenStyle.DashLine))
                painter.drawPolygon(QPolygonF(sh_pts))

                if not self.is_global_view:
                    p_base = proj(ox, oy, oz)
                    if obs.get("type", "Albero") == "Albero":
                        p_mid = proj(ox, oy, oz + 5.0)
                        p_top = proj(ox, oy, oz + 9.0)
                        painter.setPen(QPen(QColor("#78350F"), 4))
                        painter.drawLine(p_base, p_mid)
                        rad_px = max(9, int(r * base_scale * 0.9))
                        painter.setBrush(QBrush(QColor("#16A34A")))
                        painter.setPen(QPen(QColor("#052E16"), 1.5))
                        painter.drawEllipse(p_top, rad_px, int(rad_px * 0.85))
                    else:
                        p_top = proj(ox, oy, oz + 12.0)
                        painter.setPen(QPen(QColor("#CBD5E1"), 3))
                        painter.drawLine(p_base, p_top)

        if not self.is_global_view and self.current_step > 0 and self.current_step < len(self.trajectory):
            curr = self.trajectory[self.current_step]
            prev = self.trajectory[max(0, self.current_step - 1)]
            vec = curr[:2] - prev[:2]
            dist = np.linalg.norm(vec)
            norm = (vec / dist) if dist > 1e-6 else np.array([1.0, 0.0])
            perp = np.array([-norm[1], norm[0]])
            hw = self.working_width / 2.0
            tz = curr[2] if len(curr) >= 3 else RouteAdvisorEngine.get_elevation(curr[0], curr[1], self.relief_scale)

            rear_xy = curr[:2] - norm * 2.2
            b_left = proj(rear_xy[0] + perp[0] * hw, rear_xy[1] + perp[1] * hw, tz + 0.7)
            b_right = proj(rear_xy[0] - perp[0] * hw, rear_xy[1] - perp[1] * hw, tz + 0.7)

            p_chassis = proj(curr[0], curr[1], tz + 1.0)
            p_ahead = proj(curr[0] + norm[0] * 3.0, curr[1] + norm[1] * 3.0, tz + 1.0)
            heading_deg = math.degrees(math.atan2(p_ahead.y() - p_chassis.y(), p_ahead.x() - p_chassis.x()))

            self._draw_tractor_sprite(painter, p_chassis, heading_deg, b_left, b_right)

        painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        painter.setPen(QColor(COLOR_PASS_MINT))
        legend = f"Ciano: Andata (1,3,5...)  |  Giallo: Ritorno (...6,4,2)  |  Zoom: {self.zoom_factor:.2f}x"
        painter.drawText(14, self.height() - 12, legend)

        self._draw_compass_rose(painter)


class MainAppWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AgriRoute — Precision Telemetry & Route Optimization")
        self.setMinimumSize(1024, 650)

        base_dir = os.path.dirname(os.path.abspath(__file__))
        self.logo_path = os.path.join(base_dir, "../Immagini/Logo_AgriRoute.png")
        if not os.path.exists(self.logo_path):
            png_files = [f for f in os.listdir(base_dir) if f.lower().endswith(".png")]
            if png_files:
                self.logo_path = os.path.join(base_dir, png_files[0])
        if os.path.exists(self.logo_path):
            self.setWindowIcon(QIcon(self.logo_path))

        self.fields_db, self.tools_db, self.tractors_db = self.load_data()
        self.pending_packets = []
        self.is_processing_dialog = False
        self.history_expanded = False
        self._saved_splitter_sizes = None
        self._current_nb_is_spray = True

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setHandleWidth(5)
        self.setCentralWidget(self.main_splitter)

        self.left_scroll = QScrollArea()
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.left_scroll.setMinimumWidth(295)

        sidebar = QWidget()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(6, 6, 6, 6)
        side_layout.setSpacing(8)

        grp_esp = QGroupBox("1. Campo & Scatola ESP32")
        ge = QVBoxLayout(grp_esp)

        field_row = QHBoxLayout()
        self.combo_fields = QComboBox()
        self.combo_fields.addItems(list(self.fields_db.keys()))
        self.combo_fields.currentIndexChanged.connect(self.recalculate_advised_routes)
        field_row.addWidget(self.combo_fields, 1)

        self.btn_rename = QPushButton("✏️")
        self.btn_rename.setFixedWidth(34)
        self.btn_rename.clicked.connect(self.rename_field)
        field_row.addWidget(self.btn_rename)

        self.btn_delete = QPushButton("🗑️")
        self.btn_delete.setFixedWidth(34)
        self.btn_delete.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white;")
        self.btn_delete.clicked.connect(self.delete_field)
        field_row.addWidget(self.btn_delete)
        ge.addLayout(field_row)

        self.lbl_conn_status = QLabel("📡 In ascolto Wi-Fi (Porta 5055)...")
        self.lbl_conn_status.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")
        self.lbl_conn_status.setWordWrap(True)
        ge.addWidget(self.lbl_conn_status)

        self.btn_pull_esp = QPushButton("📥 Scarica Dati da Scatola ESP32")
        self.btn_pull_esp.setStyleSheet(
            f"background-color: {COLOR_ESP_ORANGE}; color: white; font-weight: bold; padding: 9px; border: none;"
        )
        self.btn_pull_esp.clicked.connect(self.request_esp32_sync)
        ge.addWidget(self.btn_pull_esp)

        side_layout.addWidget(grp_esp)

        grp_calc = QGroupBox("2. Real-Time Telemetry & Passate")
        gc = QVBoxLayout(grp_calc)

        gc.addWidget(QLabel("Trattore selezionato:"))
        self.combo_tractors = QComboBox()
        self.update_tractors_combo()
        self.combo_tractors.currentIndexChanged.connect(self.recalculate_advised_routes)
        gc.addWidget(self.combo_tractors)

        gc.addWidget(QLabel("Attrezzo collegato:"))
        self.combo_tools = QComboBox()
        self.update_tools_combo()
        self.combo_tools.currentIndexChanged.connect(self.recalculate_advised_routes)
        gc.addWidget(self.combo_tools)

        gc.addWidget(QLabel("⚡ Velocità Simulazione (1x -> 50x):"))
        self.slider_speed = QSlider(Qt.Orientation.Horizontal)
        self.slider_speed.setRange(1, 50)
        self.slider_speed.setValue(30)
        self.slider_speed.valueChanged.connect(self.on_speed_changed)
        gc.addWidget(self.slider_speed)

        self.lbl_route_info = QLabel("Stato Rilievo: -")
        self.lbl_route_info.setWordWrap(True)
        self.lbl_route_info.setStyleSheet(f"color: {COLOR_PASS_MINT}; font-weight: bold;")
        gc.addWidget(self.lbl_route_info)

        self.lbl_metrics = QLabel("Tracciato: 0 m | Svolte: 0 | Dislivello: +0 m | Gasolio: 0.0 L")
        self.lbl_metrics.setStyleSheet(
            f"color: {COLOR_PASS_CYAN}; font-weight: bold; background-color: {COLOR_INPUT_DARK}; "
            f"padding: 8px; border-radius: 6px; border: 1px solid #223B2D;"
        )
        self.lbl_metrics.setWordWrap(True)
        gc.addWidget(self.lbl_metrics)

        self.btn_preview_passes = QPushButton("🚜 Avvia Trattore su Passate Consigliate")
        self.btn_preview_passes.setStyleSheet(
            f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold; padding: 9px; border: none;"
        )
        self.btn_preview_passes.clicked.connect(self.start_route_preview)
        gc.addWidget(self.btn_preview_passes)

        side_layout.addWidget(grp_calc)

        self.logo_box = QFrame()
        self.logo_box.setStyleSheet(
            f"background-color: {COLOR_BG_DARK}; "
            "border: 1px solid #1E3326; "
            "border-radius: 10px;"
        )
        logo_l = QVBoxLayout(self.logo_box)
        logo_l.setContentsMargins(10, 12, 10, 12)
        logo_l.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.lbl_sidebar_logo = QLabel()
        self.lbl_sidebar_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_sidebar_logo.setStyleSheet("background: transparent; border: none;")
        self._raw_logo_pix = QPixmap(self.logo_path)
        if self._raw_logo_pix.isNull():
            self.lbl_sidebar_logo.setText(
                "<span style='font-weight:700; font-size:32px; color:#F3F4F6;'>Agri</span>"
                "<span style='font-weight:300; font-size:32px; color:#D1D5DB;'>Route</span>"
            )
        else:
            self.lbl_sidebar_logo.setPixmap(
                self._raw_logo_pix.scaledToWidth(250, Qt.TransformationMode.SmoothTransformation)
            )
        logo_l.addWidget(self.lbl_sidebar_logo)

        side_layout.addWidget(self.logo_box, 1)

        self.left_scroll.setWidget(sidebar)
        self.main_splitter.addWidget(self.left_scroll)

        center_panel = QWidget()
        center_panel.setMinimumWidth(420)
        cl = QVBoxLayout(center_panel)
        cl.setContentsMargins(2, 6, 2, 6)

        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self.on_tab_changed)

        self.canvas_global = MapCanvas(is_global_view=True)
        self.tabs.addTab(self.canvas_global, "🛰️ Azienda Agricola 2D")

        self.tab_field_dedicated = QWidget()
        fd_layout = QVBoxLayout(self.tab_field_dedicated)
        fd_layout.setContentsMargins(6, 6, 6, 6)
        fd_layout.setSpacing(6)

        cam_bar = QGroupBox("🎥 Controlli Camera Satellitare 3D")
        cam_l = QHBoxLayout(cam_bar)
        cam_l.setContentsMargins(10, 8, 10, 8)
        cam_l.addWidget(QLabel("Inclinazione 3D:"))
        self.slider_tilt = QSlider(Qt.Orientation.Horizontal)
        self.slider_tilt.setRange(0, 68)
        self.slider_tilt.setValue(46)
        self.slider_tilt.valueChanged.connect(self.update_camera)
        cam_l.addWidget(self.slider_tilt)

        cam_l.addWidget(QLabel("Azimut / Rotazione:"))
        self.slider_yaw = QSlider(Qt.Orientation.Horizontal)
        self.slider_yaw.setRange(-180, 180)
        self.slider_yaw.setValue(-22)
        self.slider_yaw.valueChanged.connect(self.update_camera)
        cam_l.addWidget(self.slider_yaw)
        fd_layout.addWidget(cam_bar)

        self.canvas_single = MapCanvas(is_global_view=False)
        fd_layout.addWidget(self.canvas_single, 1)

        self.tabs.addTab(self.tab_field_dedicated, "🌾 Campo Dedicato 3D")

        self.tab_fleet = QWidget()
        self.setup_unified_fleet_dashboard()
        self.tabs.addTab(self.tab_fleet, "🚜 Parco Mezzi")

        self.tab_history = QWidget()
        self.setup_history_tab()
        self.tabs.addTab(self.tab_history, "📋 Storico")

        cl.addWidget(self.tabs)
        self.main_splitter.addWidget(center_panel)

        self.right_panel = QWidget()
        self.right_panel.setMinimumWidth(345)
        self.setup_quaderno_campagna_panel()
        self.main_splitter.addWidget(self.right_panel)

        self.main_splitter.setStretchFactor(0, 2)
        self.main_splitter.setStretchFactor(1, 5)
        self.main_splitter.setStretchFactor(2, 3)

        self.sync_overlay = SyncSpinnerOverlay(center_panel)

        self.receiver = ESP32ReceiverThread(port=APP_SYNC_PORT)
        self.receiver.packet_received.connect(self.enqueue_esp32_packet)
        self.receiver.start()

        self.on_speed_changed(self.slider_speed.value())
        self.recalculate_advised_routes()

    def setup_quaderno_campagna_panel(self):
        rl = QVBoxLayout(self.right_panel)
        rl.setContentsMargins(4, 6, 6, 6)

        grp_notebook = QGroupBox("📒 Quaderno di Campagna (QdCA)")
        gn = QVBoxLayout(grp_notebook)
        gn.setSpacing(6)

        self.lbl_notebook_field = QLabel("Campo attivo: -")
        self.lbl_notebook_field.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")
        self.lbl_notebook_field.setWordWrap(True)
        gn.addWidget(self.lbl_notebook_field)

        sel_lbl = QLabel("Importa dati da intervento in Storico:")
        sel_lbl.setStyleSheet(f"color: {COLOR_PASS_MINT}; font-weight: bold; font-size: 12px;")
        gn.addWidget(sel_lbl)

        self.combo_hist_source = QComboBox()
        self.combo_hist_source.currentIndexChanged.connect(self.on_history_source_selected)
        gn.addWidget(self.combo_hist_source)

        self.lbl_nb_auto_summary = QLabel("Nessun intervento registrato nello storico.")
        self.lbl_nb_auto_summary.setWordWrap(True)
        self.lbl_nb_auto_summary.setStyleSheet(
            f"color: #E5E7EB; background-color: {COLOR_INPUT_DARK}; padding: 7px; "
            f"border-radius: 6px; border: 1px solid #264032; font-size: 12px;"
        )
        gn.addWidget(self.lbl_nb_auto_summary)

        nb_scroll = QScrollArea()
        nb_scroll.setWidgetResizable(True)
        nb_scroll.setFrameShape(QFrame.Shape.NoFrame)
        nb_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        nb_form_widget = QWidget()
        self.nb_form = QFormLayout(nb_form_widget)
        self.nb_form.setContentsMargins(2, 4, 2, 2)
        self.nb_form.setSpacing(6)

        self.nb_crop = QLineEdit()
        self.nb_crop.setPlaceholderText("Es. Mais, Frumento, Soia...")
        self.nb_form.addRow("Coltura:", self.nb_crop)

        self.nb_phenology = QLineEdit()
        self.nb_phenology.setPlaceholderText("Es. 4-6 foglie, Semina, Pre-emergenza...")
        self.nb_form.addRow("Fase Fenologica:", self.nb_phenology)

        self.lbl_nb_target = QLabel("Avversità:")
        self.nb_target = QLineEdit()
        self.nb_target.setPlaceholderText("Es. Infestanti dicotiledoni, Giavone...")
        self.nb_form.addRow(self.lbl_nb_target, self.nb_target)

        self.lbl_nb_product = QLabel("Fitofarmaco:")
        self.nb_product = QLineEdit()
        self.nb_product.setPlaceholderText("Nome commerciale fitofarmaco...")
        self.nb_form.addRow(self.lbl_nb_product, self.nb_product)

        self.lbl_nb_dose = QLabel("Dose/ha:")
        self.dose_widget = QWidget()
        dose_row = QHBoxLayout(self.dose_widget)
        dose_row.setContentsMargins(0, 0, 0, 0)
        self.nb_dose = QDoubleSpinBox()
        self.nb_dose.setRange(0.0, 2000.0)
        self.nb_dose.setDecimals(2)
        self.nb_dose.setValue(1.50)
        self.nb_dose.valueChanged.connect(self._update_notebook_totals)
        dose_row.addWidget(self.nb_dose)

        self.nb_dose_unit = QComboBox()
        self.nb_dose_unit.addItems(["L/ha", "kg/ha", "dosi/ha"])
        self.nb_dose_unit.currentIndexChanged.connect(self._update_notebook_totals)
        dose_row.addWidget(self.nb_dose_unit)
        self.nb_form.addRow(self.lbl_nb_dose, self.dose_widget)

        self.lbl_nb_phi = QLabel("Carenza:")
        self.nb_phi_days = QSpinBox()
        self.nb_phi_days.setRange(0, 180)
        self.nb_phi_days.setValue(30)
        self.nb_phi_days.setSuffix(" gg")
        self.nb_form.addRow(self.lbl_nb_phi, self.nb_phi_days)

        self.nb_weather = QLineEdit("Sereno, Vento < 2 m/s, 18°C")
        self.nb_form.addRow("Meteo:", self.nb_weather)

        self.nb_operator = QLineEdit()
        self.nb_operator.setPlaceholderText("Operatore / N° Patentino...")
        self.nb_form.addRow("Operatore:", self.nb_operator)

        nb_scroll.setWidget(nb_form_widget)
        gn.addWidget(nb_scroll, 2)

        self.lbl_nb_calc = QLabel("Sup. netta: 0.00 ha")
        self.lbl_nb_calc.setWordWrap(True)
        self.lbl_nb_calc.setStyleSheet(
            f"color: {COLOR_PASS_MINT}; font-weight: bold; background-color: {COLOR_INPUT_DARK}; "
            f"padding: 6px; border-radius: 6px; border: 1px solid #223B2D; font-size: 12px;"
        )
        gn.addWidget(self.lbl_nb_calc)

        btn_save_nb = QPushButton("💾 Conferma e Salva nel Quaderno")
        btn_save_nb.setStyleSheet(
            f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold; padding: 8px; border: none;"
        )
        btn_save_nb.clicked.connect(self.save_notebook_entry)
        gn.addWidget(btn_save_nb)

        lbl_reg = QLabel("Registrazioni QdCA salvate:")
        lbl_reg.setStyleSheet("color: #9CA3AF; font-size: 12px;")
        gn.addWidget(lbl_reg)

        self.table_notebook = QTableWidget(0, 6)
        self.table_notebook.setHorizontalHeaderLabels(
            ["Data", "Coltura / Attività", "Prodotto", "Carenza", "Qtà Prodotto", ""]
        )
        nh = self.table_notebook.horizontalHeader()
        nh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        nh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        nh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        nh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        nh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        nh.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_notebook.verticalHeader().setVisible(False)
        self.table_notebook.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table_notebook.setWordWrap(True)
        self.table_notebook.setAlternatingRowColors(True)
        self.table_notebook.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_notebook.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        gn.addWidget(self.table_notebook, 2)

        sc_del_nb = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.table_notebook)
        sc_del_nb.activated.connect(self._delete_selected_notebook_row)

        rl.addWidget(grp_notebook)

    def _infer_tool_category_from_label(self, tool_label):
        for tk, tv in self.tools_db.items():
            if tk in tool_label:
                return tv.get("category", "Lavorazione Terreno")
        low = tool_label.lower()
        if "meccanic" in low:
            return "Diserbo Meccanico"
        if "diserb" in low or "barra" in low or "irror" in low:
            return "Irrorazione / Diserbo"
        if "semin" in low:
            return "Semina"
        return "Lavorazione Terreno"

    def _get_tool_info_from_label(self, tool_label):
        for tk, tv in self.tools_db.items():
            if f"{tk} ({tv['width']}m)" == tool_label or tk in tool_label:
                return tv
        return {}

    def _is_classic_operation(self, item):
        mtype = item.get("mode_type", "")
        work_lbl = item.get("work", "")
        return (
            mtype == "HEADLAND_WORK"
            or "Classica" in work_lbl
            or "Capezzagna" in work_lbl
        )

    def _is_giro2_operation(self, item):
        mtype = item.get("mode_type", "")
        work_lbl = item.get("work", "")
        return (
            mtype == "FIRST_WORK_SURVEY"
            or "Giro 2" in work_lbl
            or "Ottimizzata Base" in work_lbl
        )

    def _parse_first_float(self, val_str):
        if not val_str or val_str == "-":
            return 0.0
        try:
            token = str(val_str).replace("+", "").strip().split(" ")[0]
            return float(token)
        except ValueError:
            return 0.0

    def _refresh_history_source_combo(self, fname, select_hist_id=None):
        self.combo_hist_source.blockSignals(True)
        self.combo_hist_source.clear()
        if fname not in self.fields_db:
            self.combo_hist_source.blockSignals(False)
            self.on_history_source_selected(0)
            return

        f_data = self.fields_db[fname]
        hist = f_data.get("history", [])
        nb_by_id = {e.get("hist_id"): e for e in f_data.get("notebook", []) if e.get("hist_id")}

        for item in reversed(hist):
            hid = item.get("id")
            status_ico = "✅" if hid in nb_by_id else "⏳"
            date_short = item.get("date", "-")
            work_short = item.get("work", "-").split("(")[0].strip()
            tool_short = item.get("tool", "-").split("(")[0].strip()
            self.combo_hist_source.addItem(f"{status_ico} {date_short} • {work_short} ({tool_short})", hid)

        if select_hist_id:
            idx = self.combo_hist_source.findData(select_hist_id)
            if idx >= 0:
                self.combo_hist_source.setCurrentIndex(idx)

        self.combo_hist_source.blockSignals(False)
        self.on_history_source_selected(self.combo_hist_source.currentIndex())

    def on_history_source_selected(self, idx):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db or self.combo_hist_source.count() == 0:
            self.lbl_nb_auto_summary.setText(
                "Nessun intervento presente nello Storico.\nScarica un giro da ESP32 per precompilare il Quaderno."
            )
            self._update_notebook_totals()
            return

        f_data = self.fields_db[fname]
        hid = self.combo_hist_source.currentData()
        hist_item = next((h for h in f_data.get("history", []) if h.get("id") == hid), None)
        if not hist_item:
            return

        net_ha = self._get_current_net_area_ha(fname)
        tool_lbl = hist_item.get("tool", "-")
        cat = self._infer_tool_category_from_label(tool_lbl)
        is_spray = (cat == "Irrorazione / Diserbo")
        self._current_nb_is_spray = is_spray

        self.lbl_nb_auto_summary.setText(
            f"<b>Data/Ora:</b> {hist_item.get('date', '-')}<br>"
            f"<b>Attività:</b> {hist_item.get('work', '-')}<br>"
            f"<b>Mezzi:</b> {hist_item.get('tractor', '-')} + {tool_lbl}<br>"
            f"<b>Superficie trattata/lavorata:</b> {net_ha:.2f} ha"
        )

        self.lbl_nb_target.setVisible(is_spray)
        self.nb_target.setVisible(is_spray)
        self.lbl_nb_product.setVisible(is_spray)
        self.nb_product.setVisible(is_spray)
        self.lbl_nb_dose.setVisible(is_spray)
        self.dose_widget.setVisible(is_spray)
        self.lbl_nb_phi.setVisible(is_spray)
        self.nb_phi_days.setVisible(is_spray)

        existing_nb = next((e for e in f_data.get("notebook", []) if e.get("hist_id") == hid), None)
        if existing_nb:
            self.nb_crop.setText(existing_nb.get("crop", ""))
            self.nb_phenology.setText(existing_nb.get("phenology", ""))
            if is_spray:
                self.nb_target.setText(existing_nb.get("target", ""))
                self.nb_product.setText(existing_nb.get("product", ""))
                self.nb_dose.setValue(float(existing_nb.get("dose_val", 1.50)))
                u_idx = self.nb_dose_unit.findText(existing_nb.get("dose_unit", "L/ha"))
                if u_idx >= 0:
                    self.nb_dose_unit.setCurrentIndex(u_idx)
                self.nb_phi_days.setValue(int(existing_nb.get("phi_days", 30)))
            else:
                self.nb_target.clear()
                self.nb_product.clear()
                self.nb_dose.setValue(0.0)
            self.nb_weather.setText(existing_nb.get("weather", ""))
            if existing_nb.get("operator"):
                self.nb_operator.setText(existing_nb.get("operator", ""))
        else:
            self.nb_target.clear()
            self.nb_product.clear()
            if is_spray:
                self.nb_dose.setValue(1.50)
                self.nb_dose_unit.setCurrentText("L/ha")
            else:
                self.nb_dose.setValue(0.0)

            if not self.nb_operator.text().strip():
                for e in reversed(f_data.get("notebook", [])):
                    if e.get("operator") and e.get("operator") != "-":
                        self.nb_operator.setText(e.get("operator"))
                        break

        self._update_notebook_totals()

    def on_history_row_clicked(self, row, col):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db:
            return
        hist = self.fields_db[fname].get("history", [])
        rev_idx = len(hist) - 1 - row
        if 0 <= rev_idx < len(hist):
            hid = hist[rev_idx].get("id")
            if self.history_expanded:
                self.toggle_expand_history()
            self._refresh_history_source_combo(fname, select_hist_id=hid)

    def _get_current_net_area_ha(self, fname):
        if fname not in self.fields_db:
            return 0.0
        f_data = self.fields_db[fname]
        area_m2 = f_data["poly"].area
        obstacles = f_data.get("obstacles", [])
        if obstacles:
            obs_union = unary_union([Point(o["x"], o["y"]).buffer(o["radius"]) for o in obstacles])
            net_poly = f_data["poly"].difference(obs_union)
            if not net_poly.is_empty:
                area_m2 = net_poly.area
        return round(area_m2 / 10000.0, 2)

    def _update_notebook_totals(self):
        fname = self.combo_fields.currentText()
        net_ha = self._get_current_net_area_ha(fname)
        parts = [f"Sup. netta: {net_ha:.2f} ha"]

        if self._current_nb_is_spray:
            unit = self.nb_dose_unit.currentText().split("/")[0]
            dose_v = self.nb_dose.value()
            hid = self.combo_hist_source.currentData()
            hist_item = None
            if fname in self.fields_db:
                hist_item = next((h for h in self.fields_db[fname].get("history", []) if h.get("id") == hid), None)

            if hist_item is not None:
                tot_prod, _ = self._compute_product_usage_and_savings(self.fields_db[fname], hist_item, dose_v, net_ha)
            else:
                tot_prod = round(net_ha * dose_v, 2)
            parts.append(f"Prodotto: {tot_prod:.2f} {unit}")
        else:
            parts.append("Operazione meccanica / non di diserbo (nessun prodotto chimico)")

        self.lbl_nb_calc.setText("  |  ".join(parts))

    def _compute_product_usage_and_savings(self, f_data, hist_item, dose_val, net_ha):
        tool_lbl = hist_item.get("tool", "")
        cat = self._infer_tool_category_from_label(tool_lbl)
        if cat != "Irrorazione / Diserbo" or dose_val <= 0.0:
            return None, None

        t_info = self._get_tool_info_from_label(tool_lbl)
        tool_w = t_info.get("width", 6.0)
        obstacles = f_data.get("obstacles", [])
        relief = f_data.get("relief", 0.0)

        classic_item = next(
            (h for h in reversed(f_data.get("history", []))
             if self._is_classic_operation(h) and h.get("tool") == tool_lbl),
            None,
        )
        if classic_item and float(classic_item.get("distance_m", 0.0)) > 0.0:
            c_dist = float(classic_item.get("distance_m", 0.0))
            c_turns = int(classic_item.get("turns_count", 0))
        else:
            c_dist, _, c_turns, _ = RouteAdvisorEngine.compute_classic_kinematics(
                f_data["poly"], tool_w, obstacles=obstacles, relief_scale=relief
            )

        _, _, opt3d_dist, _, opt3d_turns, _ = RouteAdvisorEngine.compute_advised_passes(
            f_data["poly"], tool_w, obstacles=obstacles, relief_scale=relief
        )

        classic_extra_m = max(0.0, c_dist - opt3d_dist)
        classic_waste_ha = ((classic_extra_m * tool_w * 0.65) + (max(c_turns, opt3d_turns) * (tool_w * tool_w * 0.22))) / 10000.0
        classic_waste_ha = round(classic_waste_ha, 4)

        classic_total_qty = round((net_ha + classic_waste_ha) * dose_val, 2)

        if self._is_classic_operation(hist_item):
            return classic_total_qty, 0.0

        row_dist = float(hist_item.get("distance_m", 0.0))
        row_turns = int(hist_item.get("turns_count", 0))
        if row_dist <= 0.0:
            row_dist = opt3d_dist
        if row_turns <= 0:
            row_turns = opt3d_turns

        excess_over_3d_m = max(0.0, row_dist - opt3d_dist)
        excess_turns = max(0, row_turns - opt3d_turns)
        row_overlap_ha = ((excess_over_3d_m * tool_w * 0.50) + (excess_turns * (tool_w * tool_w * 0.18))) / 10000.0

        if self._is_giro2_operation(hist_item):
            min_giro2_overlap = max(
                (len(obstacles) * (tool_w * tool_w * 0.45)) / 10000.0,
                classic_waste_ha * 0.42,
            )
            row_overlap_ha = max(row_overlap_ha, min_giro2_overlap)

        row_total_qty = round((net_ha + row_overlap_ha) * dose_val, 2)
        saved_qty = round(classic_total_qty - row_total_qty, 2)
        return row_total_qty, saved_qty

    def save_notebook_entry(self):
        fname = self.combo_fields.currentText()
        if not fname or fname not in self.fields_db:
            return
        if self.combo_hist_source.count() == 0:
            QMessageBox.warning(self, "Storico vuoto", "Non c'è alcun intervento nello Storico da registrare.")
            return

        crop = self.nb_crop.text().strip()
        if not crop:
            QMessageBox.warning(self, "Dato mancante", "Inserisci almeno la Coltura interessata.")
            return

        hid = self.combo_hist_source.currentData()
        f_data = self.fields_db[fname]
        hist_item = next((h for h in f_data.get("history", []) if h.get("id") == hid), None)
        if not hist_item:
            return

        net_ha = self._get_current_net_area_ha(fname)
        tool_lbl = hist_item.get("tool", "")
        is_spray = (self._infer_tool_category_from_label(tool_lbl) == "Irrorazione / Diserbo")
        operator_str = self.nb_operator.text().strip() or "-"

        if is_spray:
            unit = self.nb_dose_unit.currentText().split("/")[0]
            dose_v = self.nb_dose.value()
            prod_name = self.nb_product.text().strip() or "Prodotto non spec."
            tot_prod_val, saved_prod_val = self._compute_product_usage_and_savings(f_data, hist_item, dose_v, net_ha)

            prod_qty_str = f"{tot_prod_val:.2f} {unit}" if (tot_prod_val is not None and dose_v > 0) else "-"
            if saved_prod_val is None or dose_v <= 0:
                saved_prod_str = "-"
            elif saved_prod_val > 0.0:
                saved_prod_str = f"+{saved_prod_val:.2f} {unit}"
            elif saved_prod_val < 0.0:
                saved_prod_str = f"{saved_prod_val:.2f} {unit}"
            else:
                saved_prod_str = f"0.00 {unit}"
            dose_full_str = f"{dose_v:.2f} {self.nb_dose_unit.currentText()}" if dose_v > 0 else "-"
            target_str = self.nb_target.text().strip() or "Infestanti"
            phi_val = self.nb_phi_days.value()
        else:
            dose_v = 0.0
            prod_name = "-"
            prod_qty_str = "-"
            saved_prod_str = "-"
            dose_full_str = "-"
            target_str = "-"
            phi_val = 0

        hist_item["product_qty"] = prod_qty_str
        hist_item["saved_product"] = saved_prod_str
        hist_item["operator"] = operator_str

        entry = {
            "hist_id": hid,
            "date": hist_item.get("date", "-"),
            "work": hist_item.get("work", "-"),
            "is_spray": is_spray,
            "crop": crop,
            "phenology": self.nb_phenology.text().strip() or "-",
            "target": target_str,
            "product": prod_name,
            "dose_val": dose_v,
            "dose_unit": self.nb_dose_unit.currentText() if is_spray else "-",
            "dose": dose_full_str,
            "total_product": prod_qty_str,
            "phi_days": phi_val,
            "weather": self.nb_weather.text().strip() or "-",
            "operator": operator_str,
            "machinery": f"{hist_item.get('tractor', '-')} + {hist_item.get('tool', '-')}",
            "area_ha": net_ha,
        }

        nb_list = f_data.setdefault("notebook", [])
        existing_idx = next((i for i, e in enumerate(nb_list) if e.get("hist_id") == hid), None)
        if existing_idx is not None:
            nb_list[existing_idx] = entry
        else:
            nb_list.append(entry)

        self.save_data()
        self.update_notebook_table(fname)
        self.update_history_table(fname)
        self._refresh_history_source_combo(fname, select_hist_id=hid)

    def update_notebook_table(self, fname):
        self.table_notebook.setRowCount(0)
        if fname not in self.fields_db:
            return
        entries = self.fields_db[fname].get("notebook", [])
        total_entries = len(entries)

        for r, item in enumerate(reversed(entries)):
            actual_idx = total_entries - 1 - r
            self.table_notebook.insertRow(r)

            self.table_notebook.setItem(r, 0, QTableWidgetItem(item.get("date", "-").split(" ")[0]))

            is_sp = item.get("is_spray", True)
            sub_col2 = item.get("target", "-") if is_sp else item.get("work", "-").split("(")[0].strip()
            self.table_notebook.setItem(r, 1, QTableWidgetItem(f"{item.get('crop', '-')}\n({sub_col2})"))

            if is_sp:
                prod_txt = item.get("product", "-")
            else:
                pheno = item.get("phenology", "-")
                prod_txt = f"-\n({pheno})" if pheno != "-" else "-"
            self.table_notebook.setItem(r, 2, QTableWidgetItem(prod_txt))

            phi_txt = f"{item.get('phi_days', 0)} gg" if is_sp else "-"
            ti_phi = QTableWidgetItem(phi_txt)
            ti_phi.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            ti_phi.setForeground(QBrush(QColor("#FACC15" if is_sp else "#6B7280")))
            self.table_notebook.setItem(r, 3, ti_phi)

            tot_str = item.get("total_product", "-") if is_sp else "-"
            ti_prod = QTableWidgetItem(tot_str)
            ti_prod.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            ti_prod.setForeground(QBrush(QColor(COLOR_PASS_MINT if tot_str != "-" else "#6B7280")))
            self.table_notebook.setItem(r, 4, ti_prod)

            btn_del = QPushButton("🗑️")
            btn_del.setFixedWidth(30)
            btn_del.setToolTip("Elimina questa registrazione dal Quaderno")
            btn_del.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white; padding: 3px;")
            btn_del.clicked.connect(lambda _, idx=actual_idx: self.delete_notebook_entry(idx))
            self.table_notebook.setCellWidget(r, 5, btn_del)

        self.table_notebook.resizeRowsToContents()

    def _delete_selected_notebook_row(self):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db:
            return
        row = self.table_notebook.currentRow()
        if row < 0:
            return
        entries = self.fields_db[fname].get("notebook", [])
        actual_idx = len(entries) - 1 - row
        self.delete_notebook_entry(actual_idx)

    def delete_notebook_entry(self, actual_idx):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db:
            return
        entries = self.fields_db[fname].get("notebook", [])
        if not (0 <= actual_idx < len(entries)):
            return

        target = entries[actual_idx]
        desc = f"{target.get('crop', '-')} ({target.get('date', '-')})"
        if QMessageBox.question(
            self,
            "Elimina Registrazione",
            f"Eliminare '{desc}' dal Quaderno di Campagna?"
        ) == QMessageBox.StandardButton.Yes:
            current_hid = self.combo_hist_source.currentData()
            removed = entries.pop(actual_idx)
            for h in self.fields_db[fname].get("history", []):
                if h.get("id") == removed.get("hist_id"):
                    h["product_qty"] = "-"
                    h["saved_product"] = "-"
                    h["operator"] = "-"
            self.save_data()
            self.update_notebook_table(fname)
            self.update_history_table(fname)
            self._refresh_history_source_combo(fname, select_hist_id=current_hid)

    def _update_sidebar_logo_scale(self):
        if hasattr(self, "_raw_logo_pix") and not self._raw_logo_pix.isNull() and hasattr(self, "logo_box"):
            avail_w = max(180, self.logo_box.width() - 24)
            target_w = min(avail_w, 340)
            self.lbl_sidebar_logo.setPixmap(
                self._raw_logo_pix.scaledToWidth(target_w, Qt.TransformationMode.SmoothTransformation)
            )

    def showEvent(self, event):
        super().showEvent(event)
        if not hasattr(self, "_sized"):
            self._sized = True
            w = self.width()
            self.main_splitter.setSizes([int(w * 0.22), int(w * 0.46), int(w * 0.32)])
        QTimer.singleShot(50, self._update_sidebar_logo_scale)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "sync_overlay"):
            self.sync_overlay.resize(self.sync_overlay.parent().size())
        self._update_sidebar_logo_scale()

    def on_tab_changed(self, idx):
        if idx != 3 and self.history_expanded:
            self.toggle_expand_history()

    def toggle_expand_history(self):
        if not self.history_expanded:
            self._saved_splitter_sizes = self.main_splitter.sizes()
            self.left_scroll.hide()
            self.right_panel.hide()
            self.history_expanded = True
            self.btn_expand_hist.setText("↙️ Ripristina Layout")
            self.btn_expand_hist.setStyleSheet(
                f"background-color: {COLOR_PASS_CYAN}; color: #04120A; font-weight: bold; padding: 5px 10px; border: none;"
            )
        else:
            self.left_scroll.show()
            self.right_panel.show()
            if self._saved_splitter_sizes:
                self.main_splitter.setSizes(self._saved_splitter_sizes)
            self.history_expanded = False
            self.btn_expand_hist.setText("🔍 Allarga Storico")
            self.btn_expand_hist.setStyleSheet(
                f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold; padding: 5px 10px; border: none;"
            )

    def on_speed_changed(self, val):
        self.canvas_single.set_speed(val)

    def start_route_preview(self):
        if self.history_expanded:
            self.toggle_expand_history()
        self.tabs.setCurrentIndex(1)
        self.canvas_single.start_preview_animation()

    def request_esp32_sync(self):
        self.sync_overlay.resize(self.sync_overlay.parent().size())
        self.sync_overlay.start("Contatto Scatola ESP32...", "Richiesta invio pacchetti via Wi-Fi...")
        QTimer.singleShot(900, self.sync_overlay.stop)

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.sendto(json.dumps({"cmd": "SYNC_NOW"}).encode("utf-8"), ("127.0.0.1", ESP_COMMAND_PORT))
            sock.close()
        except Exception:
            pass

    def enqueue_esp32_packet(self, pkt):
        self.pending_packets.append(pkt)
        if not self.is_processing_dialog:
            self._process_next_packet()

    def _get_classic_baseline_fuel(self, f_data, tractor_name, tool_label, tool_w, cons_lh):
        for entry in reversed(f_data.get("history", [])):
            if self._is_classic_operation(entry) and entry.get("tractor") == tractor_name and entry.get("tool") == tool_label:
                try:
                    return float(str(entry.get("fuel", "0")).replace("L", "").strip())
                except ValueError:
                    pass

        c_dist, c_climb, c_turns, c_deg = RouteAdvisorEngine.compute_classic_kinematics(
            f_data["poly"],
            tool_w,
            obstacles=f_data.get("obstacles", []),
            relief_scale=f_data.get("relief", 0.0),
        )
        return RouteAdvisorEngine.compute_fuel_consumption(
            c_dist, cons_lh, climb_m=c_climb, turns_count=c_turns, turn_angle_deg=c_deg, mode_type="HEADLAND_WORK"
        )

    def _recalculate_all_history_savings(self, f_data):
        hist = f_data.get("history", [])
        nb_by_id = {e.get("hist_id"): e for e in f_data.get("notebook", []) if e.get("hist_id")}
        net_ha = round(f_data["poly"].area / 10000.0, 2)
        if f_data.get("obstacles"):
            obs_union = unary_union([Point(o["x"], o["y"]).buffer(o["radius"]) for o in f_data["obstacles"]])
            np_poly = f_data["poly"].difference(obs_union)
            if not np_poly.is_empty:
                net_ha = round(np_poly.area / 10000.0, 2)

        for item in hist:
            if not item.get("id"):
                item["id"] = str(uuid.uuid4())[:8]

            hid = item["id"]
            tool_lbl = item.get("tool", "")
            t_info = self._get_tool_info_from_label(tool_lbl)
            tool_w = t_info.get("width", 6.0)
            is_spray = (self._infer_tool_category_from_label(tool_lbl) == "Irrorazione / Diserbo")
            is_classic = self._is_classic_operation(item)
            is_giro2 = self._is_giro2_operation(item)

            needs_kin = (
                (float(item.get("climb_m", 0.0)) <= 0.0 and f_data.get("relief", 0.0) > 0.01)
                or int(item.get("turns_count", 0)) <= 0
                or float(item.get("distance_m", 0.0)) <= 0.0
            )
            if needs_kin:
                if is_classic:
                    d_est, c_est, t_est, _ = RouteAdvisorEngine.compute_classic_kinematics(
                        f_data["poly"], tool_w, obstacles=f_data.get("obstacles", []), relief_scale=f_data.get("relief", 0.0)
                    )
                elif is_giro2:
                    d_est, c_est, t_est, _ = RouteAdvisorEngine.compute_giro2_base_kinematics(
                        f_data["poly"], tool_w, obstacles=f_data.get("obstacles", []), relief_scale=f_data.get("relief", 0.0)
                    )
                else:
                    _, _, d_est, c_est, t_est, _ = RouteAdvisorEngine.compute_advised_passes(
                        f_data["poly"], tool_w, obstacles=f_data.get("obstacles", []), relief_scale=f_data.get("relief", 0.0)
                    )
                if float(item.get("distance_m", 0.0)) <= 0.0:
                    item["distance_m"] = d_est
                if float(item.get("climb_m", 0.0)) <= 0.0:
                    item["climb_m"] = c_est
                if int(item.get("turns_count", 0)) <= 0:
                    item["turns_count"] = t_est

            if is_classic:
                item["saved"] = "0.0 L"
            else:
                try:
                    actual_fuel = float(str(item.get("fuel", "0.0")).replace("L", "").strip())
                    trac = item.get("tractor", "")
                    cons_lh = self.tractors_db.get(trac, {}).get("consumption_lh", 18.0)
                    classic_ref = self._get_classic_baseline_fuel(f_data, trac, tool_lbl, tool_w, cons_lh)
                    saved_l = round(max(0.0, classic_ref - actual_fuel), 1)
                    item["saved"] = f"{saved_l:.1f} L"
                except ValueError:
                    item["saved"] = "0.0 L"

            nb_entry = nb_by_id.get(hid)
            if nb_entry:
                op_val = str(nb_entry.get("operator", "")).strip()
                item["operator"] = op_val if op_val else "-"
            elif not item.get("operator"):
                item["operator"] = "-"

            if not is_spray:
                item["product_qty"] = "-"
                item["saved_product"] = "-"
            else:
                if nb_entry:
                    dose_v = float(nb_entry.get("dose_val", 0.0))
                    unit = str(nb_entry.get("dose_unit", "L/ha")).split("/")[0]
                    if dose_v > 0.0:
                        tot_p, s_prod = self._compute_product_usage_and_savings(f_data, item, dose_v, net_ha)
                        item["product_qty"] = f"{tot_p:.2f} {unit}" if tot_p is not None else "-"
                        nb_entry["total_product"] = item["product_qty"]
                        if s_prod is None:
                            item["saved_product"] = "-"
                        elif s_prod > 0.0:
                            item["saved_product"] = f"+{s_prod:.2f} {unit}"
                        elif s_prod < 0.0:
                            item["saved_product"] = f"{s_prod:.2f} {unit}"
                        else:
                            item["saved_product"] = f"0.00 {unit}"
                    else:
                        item["product_qty"] = "-"
                        item["saved_product"] = "-"
                else:
                    item["product_qty"] = "-"
                    item["saved_product"] = "-"

            item.pop("mixture", None)
            item.pop("saved_mixture", None)

    def _process_next_packet(self):
        if not self.pending_packets:
            self.is_processing_dialog = False
            return

        self.is_processing_dialog = True
        self.sync_overlay.stop()
        pkt = self.pending_packets.pop(0)

        ptype = pkt.get("packet_type")
        fname = pkt.get("field_name", "Campo Rilevato")
        coords = pkt.get("coords_utm", [])

        if fname not in self.fields_db and len(coords) >= 3:
            self.fields_db[fname] = {
                "poly": Polygon(coords),
                "history": [],
                "notebook": [],
                "obstacles": [],
                "relief": 0.0,
            }
            self.combo_fields.blockSignals(True)
            self.combo_fields.addItem(fname)
            self.combo_fields.setCurrentText(fname)
            self.combo_fields.blockSignals(False)

        if fname in self.fields_db:
            f_data = self.fields_db[fname]
            if len(coords) >= 3:
                f_data["poly"] = Polygon(coords)

            new_hist_id = None

            if ptype == "PERIMETER":
                f_data["obstacles"] = []
                f_data["relief"] = 0.0
                self.lbl_conn_status.setText(
                    f"📡 Giro 1: Ricevuto Perimetro '{fname}' -> Passate Ottimizzate Base (senza ostacoli) pronte."
                )
                self.lbl_conn_status.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")

            elif ptype in ("FIRST_WORK_SURVEY", "OPTIMIZED_WORK_3D", "HEADLAND_WORK"):
                dlg = AssignMachineryDialog(
                    pkt,
                    self.tractors_db,
                    self.tools_db,
                    default_tractor=self.combo_tractors.currentData(),
                    default_tool=self.combo_tools.currentData(),
                    parent=self,
                )
                dlg.exec()
                work_name, chosen_trac, chosen_tool = dlg.get_values()

                if chosen_trac:
                    idx_tr = self.combo_tractors.findData(chosen_trac)
                    if idx_tr >= 0:
                        self.combo_tractors.setCurrentIndex(idx_tr)
                if chosen_tool:
                    idx_tl = self.combo_tools.findData(chosen_tool)
                    if idx_tl >= 0:
                        self.combo_tools.setCurrentIndex(idx_tl)

                tool_info = self.tools_db.get(chosen_tool, {})
                tool_w = tool_info.get("width", 6.0)
                cons_lh = self.tractors_db[chosen_trac]["consumption_lh"] if chosen_trac in self.tractors_db else 18.0
                tool_label = f"{chosen_tool} ({tool_w}m)" if chosen_tool else "-"

                if "obstacles" in pkt and pkt["obstacles"]:
                    f_data["obstacles"] = pkt["obstacles"]
                if "relief" in pkt and pkt["relief"] > 0:
                    f_data["relief"] = pkt["relief"]

                box_dist_m = float(pkt.get("distance_m", 0.0))
                box_ref_w = float(pkt.get("ref_width", 5.0))
                scale_ratio = box_ref_w / max(tool_w, 0.5)

                if box_dist_m > 0:
                    actual_dist_m = round(box_dist_m * scale_ratio, 1)
                elif ptype == "HEADLAND_WORK":
                    actual_dist_m, _, _, _ = RouteAdvisorEngine.compute_classic_kinematics(
                        f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                    )
                elif ptype == "FIRST_WORK_SURVEY":
                    actual_dist_m, _, _, _ = RouteAdvisorEngine.compute_giro2_base_kinematics(
                        f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                    )
                else:
                    _, _, actual_dist_m, _, _, _ = RouteAdvisorEngine.compute_advised_passes(
                        f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                    )

                climb_recorded = round(float(pkt.get("climb_m", 0.0)) * scale_ratio, 1)
                turns_recorded = int(round(int(pkt.get("turns_count", 0)) * scale_ratio))
                turn_deg_recorded = round(float(pkt.get("turn_angle_deg", 0.0)) * scale_ratio, 1)

                if climb_recorded <= 0.0 and turns_recorded <= 0:
                    if ptype == "HEADLAND_WORK":
                        _, climb_recorded, turns_recorded, turn_deg_recorded = RouteAdvisorEngine.compute_classic_kinematics(
                            f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                        )
                    elif ptype == "FIRST_WORK_SURVEY":
                        _, climb_recorded, turns_recorded, turn_deg_recorded = RouteAdvisorEngine.compute_giro2_base_kinematics(
                            f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                        )
                    else:
                        _, _, _, climb_recorded, turns_recorded, turn_deg_recorded = RouteAdvisorEngine.compute_advised_passes(
                            f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                        )

                if ptype == "OPTIMIZED_WORK_3D":
                    tag = "Giro 3: Ottimizzata 3D + Ostacoli"
                elif ptype == "FIRST_WORK_SURVEY":
                    tag = "Giro 2: Ottimizzata Base + Rilievo"
                else:
                    tag = "Classica (Capezzagna)"

                fuel = RouteAdvisorEngine.compute_fuel_consumption(
                    actual_dist_m,
                    cons_lh,
                    climb_m=climb_recorded,
                    turns_count=turns_recorded,
                    turn_angle_deg=turn_deg_recorded,
                    mode_type=ptype,
                )

                new_hist_id = str(uuid.uuid4())[:8]
                f_data["history"].append({
                    "id": new_hist_id,
                    "date": pkt.get("timestamp", "-"),
                    "work": f"{work_name} ({tag})",
                    "mode_type": ptype,
                    "tractor": chosen_trac or "-",
                    "tool": tool_label,
                    "operator": "-",
                    "distance_m": actual_dist_m,
                    "turns_count": turns_recorded,
                    "climb_m": climb_recorded,
                    "fuel": f"{fuel:.1f} L",
                    "product_qty": "-",
                    "saved": "0.0 L",
                    "saved_product": "-",
                })

                self._recalculate_all_history_savings(f_data)

                self.lbl_conn_status.setText(
                    f"📒 Intervento '{work_name}' importato nello Storico e pronto nel Quaderno di Campagna a destra!"
                )
                self.lbl_conn_status.setStyleSheet(f"color: {COLOR_PASS_GOLD}; font-weight: bold;")

            self.combo_fields.setCurrentText(fname)
            self.save_data()
            self.recalculate_advised_routes(select_hist_id=new_hist_id)
            if self.history_expanded:
                self.toggle_expand_history()
            self.tabs.setCurrentIndex(1)
            if new_hist_id:
                self.nb_crop.setFocus()

        self._process_next_packet()

    def recalculate_advised_routes(self, _idx=None, select_hist_id=None):
        fname = self.combo_fields.currentText()
        if not fname or fname not in self.fields_db:
            self.canvas_global.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.canvas_single.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.table_history.setRowCount(0)
            self.table_notebook.setRowCount(0)
            self.combo_hist_source.clear()
            self.lbl_notebook_field.setText("Campo attivo: -")
            return

        f_data = self.fields_db[fname]
        obstacles = f_data.get("obstacles", [])
        relief = f_data.get("relief", 0.0)

        tool_key = self.combo_tools.currentData()
        t_info = self.tools_db.get(tool_key, {})
        width = t_info.get("width", 6.0)
        tool_cat = t_info.get("category", "Lavorazione Terreno")

        advised_paths, trajectory, total_m, total_climb, turns_cnt, turn_deg = RouteAdvisorEngine.compute_advised_passes(
            f_data["poly"], width, obstacles=obstacles, relief_scale=relief
        )

        trac_key = self.combo_tractors.currentData()
        cons_lh = self.tractors_db[trac_key]["consumption_lh"] if trac_key in self.tractors_db else 18.0
        fuel = RouteAdvisorEngine.compute_fuel_consumption(
            total_m, cons_lh, climb_m=total_climb, turns_count=turns_cnt, turn_angle_deg=turn_deg, mode_type="OPTIMIZED_WORK_3D"
        )

        if obstacles or relief > 0.01:
            self.lbl_route_info.setText(
                f"🏆 Ottimizzazione 3D + Ostacoli ({len(obstacles)} ostacoli evitati + pendenze)"
            )
            self.lbl_route_info.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")
        else:
            self.lbl_route_info.setText("📐 Ottimizzazione Base (Senza Ostacoli): passate alterne (1,3,5... / ...6,4,2)")
            self.lbl_route_info.setStyleSheet(f"color: {COLOR_PASS_MINT}; font-weight: bold;")

        base_metrics = f"Tracciato: {total_m:.0f} m  |  Svolte: {turns_cnt}  |  Dislivello: +{total_climb:.0f} m  |  Gasolio: {fuel:.1f} L"
        self.lbl_metrics.setText(base_metrics)

        net_ha_lbl = self._get_current_net_area_ha(fname)
        self.lbl_notebook_field.setText(
            f"Campo attivo: {fname} • Sup. netta: {net_ha_lbl:.2f} ha (lorda {f_data['poly'].area / 10000.0:.2f} ha)"
        )

        self.canvas_global.update_view(self.fields_db, fname, advised_paths, trajectory, width, 0.0, tool_cat)
        self.canvas_single.update_view(self.fields_db, fname, advised_paths, trajectory, width, relief, tool_cat)
        self.update_history_table(fname)
        self.update_notebook_table(fname)
        self._refresh_history_source_combo(fname, select_hist_id=select_hist_id)

    def update_camera(self):
        self.canvas_single.set_camera_angles(self.slider_tilt.value(), self.slider_yaw.value())

    def setup_history_tab(self):
        layout = QVBoxLayout(self.tab_history)
        layout.setContentsMargins(6, 6, 6, 6)

        grp_hist = QGroupBox("📋 Registro Storico Lavorazioni (Clicca una riga per inviarla al Quaderno)")
        gh = QVBoxLayout(grp_hist)
        gh.setSpacing(8)

        h_top = QHBoxLayout()
        self.lbl_hist_title = QLabel("Campo: -")
        self.lbl_hist_title.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold; font-size: 14px;")
        h_top.addWidget(self.lbl_hist_title, 1)

        self.btn_expand_hist = QPushButton("🔍 Allarga Storico")
        self.btn_expand_hist.setStyleSheet(
            f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold; padding: 5px 10px; border: none;"
        )
        self.btn_expand_hist.clicked.connect(self.toggle_expand_history)
        h_top.addWidget(self.btn_expand_hist)

        btn_clear_h = QPushButton("🗑️ Azzera Storico")
        btn_clear_h.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white; padding: 5px 8px;")
        btn_clear_h.clicked.connect(self.clear_history)
        h_top.addWidget(btn_clear_h)
        gh.addLayout(h_top)

        self.lbl_hist_stats = QLabel(
            "Interventi: 0 | Distanza: 0 m | Svolte: 0 | Dislivello: +0 m | Gasolio: 0.0 L | Risparmio Gasolio: 0.0 L"
        )
        self.lbl_hist_stats.setStyleSheet(
            f"color: {COLOR_PASS_MINT}; font-weight: bold; background-color: {COLOR_INPUT_DARK}; "
            f"padding: 7px 10px; border-radius: 6px; border: 1px solid #223B2D;"
        )
        self.lbl_hist_stats.setWordWrap(True)
        gh.addWidget(self.lbl_hist_stats)

        self.table_history = QTableWidget(0, 13)
        self.table_history.setHorizontalHeaderLabels([
            "Data",
            "Lavorazione",
            "Trattore",
            "Attrezzo",
            "Operatore",
            "Percorso",
            "Svolte",
            "Dislivello",
            "Litri Gasolio",
            "Quantità Prodotto",
            "Risparmio Gasolio",
            "Risparmio Prodotto",
            "Azioni",
        ])
        hh = self.table_history.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hh.setStretchLastSection(False)
        hh.setMinimumSectionSize(55)

        self.table_history.setColumnWidth(0, 112)   # Data
        self.table_history.setColumnWidth(1, 205)   # Lavorazione
        self.table_history.setColumnWidth(2, 125)   # Trattore
        self.table_history.setColumnWidth(3, 140)   # Attrezzo
        self.table_history.setColumnWidth(4, 145)   # Operatore
        self.table_history.setColumnWidth(5, 78)    # Percorso
        self.table_history.setColumnWidth(6, 60)    # Svolte
        self.table_history.setColumnWidth(7, 78)    # Dislivello
        self.table_history.setColumnWidth(8, 98)    # Litri Gasolio
        self.table_history.setColumnWidth(9, 132)   # Quantità Prodotto
        self.table_history.setColumnWidth(10, 132)  # Risparmio Gasolio
        self.table_history.setColumnWidth(11, 150)  # Risparmio Prodotto
        self.table_history.setColumnWidth(12, 56)   # Azioni

        self.table_history.setWordWrap(True)
        self.table_history.verticalHeader().setVisible(False)
        self.table_history.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table_history.setAlternatingRowColors(True)
        self.table_history.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_history.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table_history.cellClicked.connect(self.on_history_row_clicked)
        gh.addWidget(self.table_history)

        sc_del_hist = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.table_history)
        sc_del_hist.activated.connect(self._delete_selected_history_row)

        layout.addWidget(grp_hist)

    def _delete_selected_history_row(self):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db:
            return
        row = self.table_history.currentRow()
        if row < 0:
            return
        hist = self.fields_db[fname].get("history", [])
        actual_idx = len(hist) - 1 - row
        self.delete_history_entry(actual_idx)

    def delete_history_entry(self, actual_idx):
        fname = self.combo_fields.currentText()
        if fname not in self.fields_db:
            return
        hist = self.fields_db[fname].get("history", [])
        if not (0 <= actual_idx < len(hist)):
            return

        target = hist[actual_idx]
        desc = f"{target.get('work', '-')} ({target.get('date', '-')})"
        if QMessageBox.question(
            self,
            "Elimina Intervento",
            f"Eliminare '{desc}' dallo Storico?"
        ) == QMessageBox.StandardButton.Yes:
            hist.pop(actual_idx)
            self.save_data()
            self.update_history_table(fname)
            self._refresh_history_source_combo(fname)

    def update_history_table(self, fname):
        f_data = self.fields_db[fname]
        self._recalculate_all_history_savings(f_data)
        hist = f_data["history"]
        total_hist = len(hist)

        self.table_history.setRowCount(0)
        tot_fuel = 0.0
        tot_saved_fuel = 0.0
        tot_dist = 0.0
        tot_climb = 0.0
        tot_turns = 0

        for r, item in enumerate(reversed(hist)):
            actual_idx = total_hist - 1 - r
            self.table_history.insertRow(r)

            ftxt = item.get("fuel", "0.0 L")
            tot_fuel += self._parse_first_float(ftxt)

            saved_fuel_val = self._parse_first_float(item.get("saved", "0.0 L"))
            tot_saved_fuel += saved_fuel_val

            prod_qty_txt = item.get("product_qty", "-")
            saved_prod_txt = item.get("saved_product", "-")
            saved_prod_val = self._parse_first_float(saved_prod_txt)
            op_txt = item.get("operator", "-") or "-"

            dist_val = float(item.get("distance_m", 0.0))
            climb_val = float(item.get("climb_m", 0.0))
            turns_val = int(item.get("turns_count", 0))

            tot_dist += dist_val
            tot_climb += climb_val
            tot_turns += turns_val

            saved_fuel_txt = f"+{saved_fuel_val:.1f} L" if saved_fuel_val > 0.0 else "0.0 L"
            dist_txt = f"{dist_val:.0f} m" if dist_val > 0.0 else "-"
            turns_txt = f"{turns_val}" if turns_val > 0 else "0"
            climb_txt = f"+{climb_val:.0f} m" if climb_val > 0.0 else "0 m"

            self.table_history.setItem(r, 0, QTableWidgetItem(item.get("date", "-")))
            self.table_history.setItem(r, 1, QTableWidgetItem(item.get("work", "-")))
            self.table_history.setItem(r, 2, QTableWidgetItem(item.get("tractor", "-")))
            self.table_history.setItem(r, 3, QTableWidgetItem(item.get("tool", "-")))

            opi = QTableWidgetItem(op_txt)
            opi.setForeground(QBrush(QColor("#FDE047" if op_txt != "-" else "#6B7280")))
            self.table_history.setItem(r, 4, opi)

            di = QTableWidgetItem(dist_txt)
            di.setForeground(QBrush(QColor("#E5E7EB")))
            self.table_history.setItem(r, 5, di)

            ti = QTableWidgetItem(turns_txt)
            ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            ti.setForeground(QBrush(QColor("#38BDF8" if turns_val > 0 else "#9CA3AF")))
            self.table_history.setItem(r, 6, ti)

            ci = QTableWidgetItem(climb_txt)
            ci.setForeground(QBrush(QColor("#FACC15" if climb_val > 0.0 else "#9CA3AF")))
            self.table_history.setItem(r, 7, ci)

            fi = QTableWidgetItem(ftxt)
            fi.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            fi.setForeground(QBrush(QColor(COLOR_PASS_CYAN)))
            self.table_history.setItem(r, 8, fi)

            pi = QTableWidgetItem(prod_qty_txt)
            pi.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            pi.setForeground(QBrush(QColor(COLOR_PASS_MINT if prod_qty_txt != "-" else "#6B7280")))
            self.table_history.setItem(r, 9, pi)

            sfi = QTableWidgetItem(saved_fuel_txt)
            sfi.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            sfi.setForeground(QBrush(QColor(COLOR_LEAF_GREEN if saved_fuel_val > 0.0 else "#9CA3AF")))
            f_bold = sfi.font()
            f_bold.setBold(saved_fuel_val > 0.0)
            sfi.setFont(f_bold)
            self.table_history.setItem(r, 10, sfi)

            spi = QTableWidgetItem(saved_prod_txt)
            spi.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            if saved_prod_txt == "-":
                spi.setForeground(QBrush(QColor("#6B7280")))
            elif saved_prod_val > 0.0:
                spi.setForeground(QBrush(QColor(COLOR_LEAF_GREEN)))
                fb_p = spi.font()
                fb_p.setBold(True)
                spi.setFont(fb_p)
            elif saved_prod_val < 0.0:
                spi.setForeground(QBrush(QColor("#F87171")))
            else:
                spi.setForeground(QBrush(QColor("#9CA3AF")))
            self.table_history.setItem(r, 11, spi)

            btn_del_h = QPushButton("🗑️")
            btn_del_h.setFixedWidth(34)
            btn_del_h.setToolTip("Elimina questa riga dallo Storico")
            btn_del_h.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white; padding: 3px;")
            btn_del_h.clicked.connect(lambda _, idx=actual_idx: self.delete_history_entry(idx))
            self.table_history.setCellWidget(r, 12, btn_del_h)

        self.table_history.resizeRowsToContents()
        self.lbl_hist_title.setText(f"Campo: {fname}")
        self.lbl_hist_stats.setText(
            f"Interventi: {len(hist)}  |  Distanza: {tot_dist:.0f} m  |  Svolte: {tot_turns}  |  "
            f"Dislivello: +{tot_climb:.0f} m  |  Gasolio: {tot_fuel:.1f} L (+{tot_saved_fuel:.1f} L risp.)"
        )

    def clear_history(self):
        fname = self.combo_fields.currentText()
        if fname in self.fields_db and self.fields_db[fname]["history"]:
            if QMessageBox.question(self, "Conferma", f"Azzerare lo storico di '{fname}'?") == QMessageBox.StandardButton.Yes:
                self.fields_db[fname]["history"] = []
                self.save_data()
                self.update_history_table(fname)
                self._refresh_history_source_combo(fname)

    def rename_field(self):
        old = self.combo_fields.currentText()
        if old:
            new, ok = QInputDialog.getText(self, "Rinomina", "Nuovo nome:", text=old)
            if ok and new and new != old:
                self.fields_db[new] = self.fields_db.pop(old)
                self.combo_fields.setItemText(self.combo_fields.currentIndex(), new)
                self.save_data()
                self.recalculate_advised_routes()

    def delete_field(self):
        fname = self.combo_fields.currentText()
        if fname and QMessageBox.question(self, "Elimina", f"Eliminare '{fname}'?") == QMessageBox.StandardButton.Yes:
            del self.fields_db[fname]
            self.combo_fields.removeItem(self.combo_fields.currentIndex())
            self.save_data()
            self.recalculate_advised_routes()

    def setup_unified_fleet_dashboard(self):
        main_layout = QVBoxLayout(self.tab_fleet)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(8)

        split = QSplitter(Qt.Orientation.Vertical)
        split.setHandleWidth(5)

        top_box = QGroupBox("🚜 Gestione Trattori")
        tl = QVBoxLayout(top_box)
        tl.setSpacing(8)

        t_form = QHBoxLayout()
        self.d_trac_name = QLineEdit()
        self.d_trac_name.setPlaceholderText("Modello Trattore...")
        self.d_trac_cons = QDoubleSpinBox()
        self.d_trac_cons.setRange(1.0, 150.0)
        self.d_trac_cons.setValue(18.0)
        self.d_trac_cons.setSuffix(" L/h")
        btn_t = QPushButton("➕ Aggiungi Trattore")
        btn_t.setStyleSheet(f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold;")
        btn_t.clicked.connect(self.add_tractor)
        t_form.addWidget(self.d_trac_name, 1)
        t_form.addWidget(self.d_trac_cons)
        t_form.addWidget(btn_t)
        tl.addLayout(t_form)

        self.table_tractors = QTableWidget(0, 3)
        self.table_tractors.setHorizontalHeaderLabels(["Trattore", "Consumo", "Azioni"])
        th = self.table_tractors.horizontalHeader()
        th.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        th.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        th.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_tractors.verticalHeader().setVisible(False)
        self.table_tractors.setAlternatingRowColors(True)
        tl.addWidget(self.table_tractors)

        bottom_box = QGroupBox("🛠️ Gestione Attrezzi")
        bl = QVBoxLayout(bottom_box)
        bl.setSpacing(8)

        a_form_row1 = QHBoxLayout()
        self.d_tool_name = QLineEdit()
        self.d_tool_name.setPlaceholderText("Nome Attrezzo (es. Barra Diserbo 12m, Aratro...)...")
        self.d_tool_cat = QComboBox()
        self.d_tool_cat.addItems(TOOL_CATEGORIES)
        self.d_tool_w = QDoubleSpinBox()
        self.d_tool_w.setRange(0.5, 50.0)
        self.d_tool_w.setValue(6.0)
        self.d_tool_w.setSuffix(" m")
        btn_a = QPushButton("➕ Aggiungi Attrezzo")
        btn_a.setStyleSheet(f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold;")
        btn_a.clicked.connect(self.add_tool)

        a_form_row1.addWidget(self.d_tool_name, 2)
        a_form_row1.addWidget(self.d_tool_cat, 1)
        a_form_row1.addWidget(self.d_tool_w)
        a_form_row1.addWidget(btn_a)
        bl.addLayout(a_form_row1)

        self.table_tools = QTableWidget(0, 4)
        self.table_tools.setHorizontalHeaderLabels(["Attrezzo", "Categoria", "Larghezza", "Azioni"])
        ah = self.table_tools.horizontalHeader()
        ah.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        ah.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_tools.verticalHeader().setVisible(False)
        self.table_tools.setAlternatingRowColors(True)
        bl.addWidget(self.table_tools)

        split.addWidget(top_box)
        split.addWidget(bottom_box)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)

        main_layout.addWidget(split)
        self.refresh_tractors_table()
        self.refresh_tools_table()

    def add_tractor(self):
        n = self.d_trac_name.text().strip()
        if n:
            self.tractors_db[n] = {"consumption_lh": self.d_trac_cons.value()}
            self.d_trac_name.clear()
            self.update_tractors_combo()
            self.refresh_tractors_table()
            self.save_data()

    def update_tractors_combo(self):
        self.combo_tractors.blockSignals(True)
        self.combo_tractors.clear()
        for k, v in self.tractors_db.items():
            self.combo_tractors.addItem(f"{k} ({v['consumption_lh']} L/h)", k)
        self.combo_tractors.blockSignals(False)

    def refresh_tractors_table(self):
        self.table_tractors.setRowCount(0)
        for r, (k, v) in enumerate(self.tractors_db.items()):
            self.table_tractors.insertRow(r)
            self.table_tractors.setItem(r, 0, QTableWidgetItem(k))
            self.table_tractors.setItem(r, 1, QTableWidgetItem(f"{v['consumption_lh']} L/h"))
            b = QPushButton("🗑️")
            b.setFixedWidth(36)
            b.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white;")
            b.clicked.connect(lambda _, name=k: self.del_tractor(name))
            self.table_tractors.setCellWidget(r, 2, b)

    def del_tractor(self, name):
        if QMessageBox.question(self, "Conferma", f"Eliminare '{name}'?") == QMessageBox.StandardButton.Yes:
            del self.tractors_db[name]
            self.update_tractors_combo()
            self.refresh_tractors_table()
            self.save_data()

    def add_tool(self):
        n = self.d_tool_name.text().strip()
        if n:
            cat = self.d_tool_cat.currentText()
            self.tools_db[n] = {
                "width": self.d_tool_w.value(),
                "category": cat,
            }
            self.d_tool_name.clear()
            self.update_tools_combo()
            self.refresh_tools_table()
            self.recalculate_advised_routes()
            self.save_data()

    def update_tools_combo(self):
        self.combo_tools.blockSignals(True)
        self.combo_tools.clear()
        for k, v in self.tools_db.items():
            self.combo_tools.addItem(f"{k} ({v['width']}m)", k)
        self.combo_tools.blockSignals(False)

    def refresh_tools_table(self):
        self.table_tools.setRowCount(0)
        for r, (k, v) in enumerate(self.tools_db.items()):
            self.table_tools.insertRow(r)
            cat = v.get("category", "Lavorazione Terreno")
            self.table_tools.setItem(r, 0, QTableWidgetItem(k))
            self.table_tools.setItem(r, 1, QTableWidgetItem(cat))
            self.table_tools.setItem(r, 2, QTableWidgetItem(f"{v['width']} m"))

            b = QPushButton("🗑️")
            b.setFixedWidth(36)
            b.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white;")
            b.clicked.connect(lambda _, name=k: self.del_tool(name))
            self.table_tools.setCellWidget(r, 3, b)

    def del_tool(self, name):
        if QMessageBox.question(self, "Conferma", f"Eliminare '{name}'?") == QMessageBox.StandardButton.Yes:
            del self.tools_db[name]
            self.update_tools_combo()
            self.refresh_tools_table()
            self.recalculate_advised_routes()
            self.save_data()

    def save_data(self):
        f_out = {}
        for k, v in self.fields_db.items():
            f_out[k] = {
                "coords_utm": list(v["poly"].exterior.coords),
                "history": v["history"],
                "notebook": v.get("notebook", []),
                "obstacles": v.get("obstacles", []),
                "relief": v.get("relief", 0.0),
            }
        with open(SAVE_FILE, "w") as f:
            json.dump({"fields": f_out, "tools": self.tools_db, "tractors": self.tractors_db}, f, indent=2)

    def load_data(self):
        def_tools = {
            "Barra Diserbo Gaspardo": {
                "width": 6.0,
                "category": "Irrorazione / Diserbo",
            },
            "Seminatrice Maschio": {
                "width": 4.5,
                "category": "Semina",
            },
            "Aratro 3 Vomeri": {
                "width": 3.0,
                "category": "Lavorazione Terreno",
            },
        }
        def_trac = {
            "John Deere 6155R": {"consumption_lh": 18.0},
            "New Holland T7": {"consumption_lh": 16.5},
            "Fendt 724 Vario": {"consumption_lh": 15.0},
        }
        if not os.path.exists(SAVE_FILE):
            return {}, def_tools, def_trac
        try:
            with open(SAVE_FILE, "r") as f:
                raw = json.load(f)
            fdb = {}
            for k, v in raw.get("fields", {}).items():
                hist = v.get("history", [])
                nb_entries = v.get("notebook", [])
                nb_op_by_id = {e.get("hist_id"): e.get("operator", "-") for e in nb_entries if e.get("hist_id")}
                for h in hist:
                    if not h.get("id"):
                        h["id"] = str(uuid.uuid4())[:8]
                    if not h.get("operator"):
                        h["operator"] = nb_op_by_id.get(h["id"], "-")
                    h.pop("mixture", None)
                    h.pop("saved_mixture", None)
                for e in nb_entries:
                    e.pop("mixture_val", None)
                    e.pop("mixture_l", None)
                fdb[k] = {
                    "poly": Polygon(v["coords_utm"]),
                    "history": hist,
                    "notebook": nb_entries,
                    "obstacles": v.get("obstacles", []),
                    "relief": v.get("relief", 0.0),
                }
            tools_loaded = raw.get("tools", def_tools)
            for tk, tv in tools_loaded.items():
                tv.pop("tank_l", None)
                tv.pop("sections", None)
                tv.pop("volume_l_ha", None)
                if "category" not in tv:
                    if "meccanic" in tk.lower():
                        tv["category"] = "Diserbo Meccanico"
                    elif "diserb" in tk.lower() or "barra" in tk.lower() or "irror" in tk.lower():
                        tv["category"] = "Irrorazione / Diserbo"
                    elif "semin" in tk.lower():
                        tv["category"] = "Semina"
                    else:
                        tv["category"] = "Lavorazione Terreno"
            return fdb, tools_loaded, raw.get("tractors", def_trac)
        except Exception:
            return {}, def_tools, def_trac

    def closeEvent(self, event):
        self.save_data()
        self.receiver.stop()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyleSheet(f"""
        QMainWindow, QWidget {{ background-color: {COLOR_BG_DARK}; color: #E5E7EB; font-family: Segoe UI, sans-serif; font-size: 13px; }}
        QGroupBox {{ background-color: {COLOR_PANEL_DARK}; border: 1px solid #264032; border-radius: 10px; margin-top: 10px; padding-top: 10px; font-weight: bold; color: {COLOR_PASS_MINT}; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 5px; }}
        QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {{ background-color: {COLOR_INPUT_DARK}; border: 1px solid #264032; border-radius: 6px; padding: 5px 8px; color: white; }}
        QPushButton {{ background-color: {COLOR_FOREST_DARK}; border: 1px solid {COLOR_EMERALD_NEON}; border-radius: 7px; padding: 6px 10px; color: white; font-weight: 600; }}
        QPushButton:hover {{ border-color: {COLOR_PASS_CYAN}; }}
        QSlider::groove:horizontal {{ height: 6px; background: {COLOR_INPUT_DARK}; border-radius: 3px; border: 1px solid #264032; }}
        QSlider::handle:horizontal {{ background: {COLOR_PASS_CYAN}; width: 16px; margin: -5px 0; border-radius: 8px; }}
        QTableWidget {{ background-color: {COLOR_INPUT_DARK}; alternate-background-color: #0E1712; border: 1px solid #264032; gridline-color: #1A2E23; }}
        QHeaderView::section {{ background-color: {COLOR_PANEL_DARK}; color: {COLOR_PASS_CYAN}; padding: 6px; font-weight: bold; border: none; border-bottom: 1px solid #264032; }}
        QTabWidget::pane {{ border: 1px solid #264032; border-radius: 8px; }}
        QTabBar::tab {{ background-color: {COLOR_PANEL_DARK}; color: #9CA3AF; padding: 8px 14px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 2px; }}
        QTabBar::tab:selected {{ background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold; }}
    """)
    w = MainAppWindow()
    w.showMaximized()
    sys.exit(app.exec())