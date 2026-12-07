import sys
import json
import socket
import os
import math
import numpy as np
from shapely.geometry import Polygon, LineString, MultiLineString, Point
from shapely.affinity import rotate
from shapely.ops import nearest_points, unary_union

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal, QRectF
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPolygonF, QPixmap, QIcon, QFont,
    QLinearGradient, QRadialGradient, QPainterPath
)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QDoubleSpinBox, QLineEdit, QSlider, QPushButton, QGroupBox,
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


class AssignMachineryDialog(QDialog):
    """Finestra che compare allo scarico dati ESP32 per associare veicolo, attrezzo e lavorazione."""
    def __init__(self, pkt, tractors_db, tools_db, default_tractor=None, default_tool=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📥 Dati Ricevuti da Scatola ESP32 — Associa Mezzi")
        self.setMinimumWidth(450)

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

        if mode_type == "OPTIMIZED_WORK_3D":
            avg_speed_kmh = 8.4
            sec_per_turn = 7.5
            deg_factor = 0.035
        elif mode_type == "FIRST_WORK_SURVEY":
            avg_speed_kmh = 7.7
            sec_per_turn = 11.5
            deg_factor = 0.055
        else:  # HEADLAND_WORK (Classica)
            avg_speed_kmh = 7.5
            sec_per_turn = 14.0
            deg_factor = 0.065

        work_hours = (dist_m / 1000.0) / avg_speed_kmh
        turn_hours = ((turns_count * sec_per_turn) + (turn_angle_deg * deg_factor)) / 3600.0
        total_hours = work_hours + turn_hours

        slope_ratio = climb_m / max(dist_m, 1.0)
        slope_multiplier = 1.0 + (slope_ratio * 3.2)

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
        """Collega due punti seguendo il perimetro interno senza mai tagliare il campo in diagonale."""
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
    def __init__(self, is_global_view=False, parent=None):
        super().__init__(parent)
        self.is_global_view = is_global_view
        self.all_fields = {}
        self.active_field_name = None
        self.advised_paths = []
        self.trajectory = []
        self.working_width = 6.0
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
        self.speed_ms = 10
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
            self.speed_ms = 40 - (speed_val * 3)
            self.step_increment = 1
        elif speed_val <= 30:
            self.speed_ms = 10
            self.step_increment = speed_val - 9
        else:
            self.speed_ms = 1
            self.step_increment = (speed_val - 29) * 3

        if self.timer.isActive():
            self.timer.setInterval(self.speed_ms)

    def update_view(self, all_fields, active_name, advised_paths, trajectory, width, relief):
        field_changed = (active_name != self.active_field_name)
        self.all_fields = all_fields
        self.active_field_name = active_name
        self.advised_paths = advised_paths
        self.trajectory = trajectory
        self.working_width = width
        self.relief_scale = 0.0 if self.is_global_view else relief
        self.current_step = 0
        self.covered_polygons = []
        self.timer.stop()
        if field_changed and not self.is_global_view:
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0.0, 0.0)
        self.update()

    def start_preview_animation(self):
        if not self.is_global_view and self.trajectory:
            self.current_step = 0
            self.covered_polygons = []
            self.timer.start(self.speed_ms)

    def advance_preview(self):
        total_steps = max(len(self.trajectory) - 1, 1)
        if self.current_step < total_steps:
            next_step = min(self.current_step + self.step_increment, total_steps)
            for s in range(self.current_step, next_step):
                p1 = self.trajectory[s]
                p2 = self.trajectory[s + 1]
                direction = p2[:2] - p1[:2]
                dist = np.linalg.norm(direction)
                if dist > 0:
                    norm_dir = direction / dist
                    perp_dir = np.array([-norm_dir[1], norm_dir[0]])
                    hw = self.working_width / 2.0
                    l1, r1 = p1[:2] + perp_dir * hw, p1[:2] - perp_dir * hw
                    l2, r2 = p2[:2] + perp_dir * hw, p2[:2] - perp_dir * hw
                    band_3d = [
                        (l1[0], l1[1], RouteAdvisorEngine.get_elevation(l1[0], l1[1], self.relief_scale)),
                        (r1[0], r1[1], RouteAdvisorEngine.get_elevation(r1[0], r1[1], self.relief_scale)),
                        (r2[0], r2[1], RouteAdvisorEngine.get_elevation(r2[0], r2[1], self.relief_scale)),
                        (l2[0], l2[1], RouteAdvisorEngine.get_elevation(l2[0], l2[1], self.relief_scale)),
                    ]
                    z_curr = RouteAdvisorEngine.get_elevation(p2[0], p2[1], self.relief_scale)
                    self.covered_polygons.append((band_3d, np.array([p2[0], p2[1], z_curr]), direction))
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

        def proj(x, y, z=None):
            if self.is_global_view:
                return QPointF(cx_s + (x - cx_w) * base_scale, cy_s - (y - cy_w) * base_scale)
            if z is None:
                z = RouteAdvisorEngine.get_elevation(x, y, self.relief_scale)
            dx, dy = x - cx_w, y - cy_w
            rx = dx * cos_y - dy * sin_y
            ry = dx * sin_y + dy * cos_y
            return QPointF(cx_s + rx * base_scale, cy_s - (ry * cos_t + z * sin_t * 1.8) * base_scale)

        grid_span = span * max(1.2, 1.5 / max(self.zoom_factor, 0.25))
        painter.setPen(QPen(QColor(34, 197, 94, 32), 1))
        for gx in np.linspace(cx_w - grid_span, cx_w + grid_span, 18):
            pts = [proj(gx, gy, 0.0) for gy in np.linspace(cy_w - grid_span, cy_w + grid_span, 18)]
            for i in range(len(pts) - 1):
                painter.drawLine(pts[i], pts[i + 1])
        for gy in np.linspace(cy_w - grid_span, cy_w + grid_span, 18):
            pts = [proj(gx, gy, 0.0) for gx in np.linspace(cx_w - grid_span, cx_w + grid_span, 18)]
            for i in range(len(pts) - 1):
                painter.drawLine(pts[i], pts[i + 1])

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
            if is_act:
                active_clip_path = QPainterPath()
                active_clip_path.addPolygon(poly_q)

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

            painter.save()
            clip_path = QPainterPath()
            clip_path.addPolygon(poly_q)
            painter.setClipPath(clip_path)
            painter.setPen(QPen(QColor(134, 239, 172, 22), 1))
            brect = poly_q.boundingRect()
            for sy in np.arange(brect.top(), brect.bottom(), 5.0):
                painter.drawLine(QPointF(brect.left(), sy), QPointF(brect.right(), sy))
            painter.restore()

            border_color = QColor(COLOR_PASS_CYAN if is_act else COLOR_LEAF_GREEN)
            glow_pen = QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 65), 6.0)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(glow_pen)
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
                painter.drawText(int(pc.x() - 60), int(pc.y() + 12), f"{poly.area / 10000.0:.2f} ha • {st_txt}")

        if not self.is_global_view and active_clip_path is not None:
            painter.save()
            painter.setClipPath(active_clip_path)

            if self.advised_paths:
                has_survey = bool(self.all_fields.get(self.active_field_name, {}).get("obstacles")) or (
                    self.all_fields.get(self.active_field_name, {}).get("relief", 0.0) > 0.01
                )

                for path_3d, dir_tag in self.advised_paths:
                    scr_pts = [proj(px, py, pz) for px, py, pz in path_3d]
                    if len(scr_pts) > 1:
                        poly_path = QPolygonF(scr_pts)
                        line_c = QColor(COLOR_PASS_CYAN) if dir_tag == "OUT" else QColor(COLOR_PASS_GOLD)
                        glow_c = QColor(line_c.red(), line_c.green(), line_c.blue(), 45)
                        painter.setPen(QPen(glow_c, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                        painter.drawPolyline(poly_path)
                        painter.setPen(
                            QPen(
                                line_c,
                                2.2,
                                Qt.PenStyle.SolidLine if has_survey else Qt.PenStyle.DashLine,
                                Qt.PenCapStyle.RoundCap,
                            )
                        )
                        painter.drawPolyline(poly_path)

            if self.covered_polygons:
                painter.setBrush(QBrush(QColor(239, 68, 68, 125)))
                painter.setPen(Qt.PenStyle.NoPen)
                for band_3d, _, _ in self.covered_polygons:
                    painter.drawPolygon(QPolygonF([proj(pt[0], pt[1], pt[2]) for pt in band_3d]))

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
                    otype = obs.get("type", "Albero")
                    if otype == "Albero":
                        p_top = proj(ox, oy, oz + 9.0)
                        painter.setPen(QPen(QColor("#78350F"), 4))
                        painter.drawLine(p_base, proj(ox, oy, oz + 5.0))
                        rad_px = max(9, int(r * base_scale * 0.9))
                        painter.setBrush(QBrush(QColor("#16A34A")))
                        painter.setPen(QPen(QColor("#052E16"), 1.5))
                        painter.drawEllipse(p_top, rad_px, int(rad_px * 0.85))
                    else:
                        p_top = proj(ox, oy, oz + 12.0)
                        painter.setPen(QPen(QColor("#CBD5E1"), 3))
                        painter.drawLine(p_base, p_top)

        if not self.is_global_view and self.covered_polygons:
            _, last_pos, direction = self.covered_polygons[-1]
            tx, ty, tz = last_pos[0], last_pos[1], last_pos[2]
            norm_d = direction / (np.linalg.norm(direction) + 1e-6)
            perp_d = np.array([-norm_d[1], norm_d[0]])
            hw = self.working_width / 2.0

            rear_x = tx - norm_d[0] * 2.2
            rear_y = ty - norm_d[1] * 2.2
            b_left = proj(rear_x + perp_d[0] * hw, rear_y + perp_d[1] * hw, tz + 0.7)
            b_right = proj(rear_x - perp_d[0] * hw, rear_y - perp_d[1] * hw, tz + 0.7)

            p_chassis = proj(tx, ty, tz + 1.0)
            p_ahead = proj(tx + norm_d[0] * 3.0, ty + norm_d[1] * 3.0, tz + 1.0)
            heading_deg = math.degrees(math.atan2(p_ahead.y() - p_chassis.y(), p_ahead.x() - p_chassis.x()))

            self._draw_tractor_sprite(painter, p_chassis, heading_deg, b_left, b_right)

        painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        painter.setPen(QColor(COLOR_PASS_MINT))
        legend = "Ciano: Andata (1,3,5...)  |  Giallo: Ritorno (...6,4,2)  |  Zoom: " + f"{self.zoom_factor:.2f}x"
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

        self.lbl_metrics = QLabel("Tracciato: 0 m | Svolte: 0 | Dislivello: +0 m | Consumo: 0.0 L")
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
        self.right_panel.setMinimumWidth(290)
        rl = QVBoxLayout(self.right_panel)
        rl.setContentsMargins(4, 6, 6, 6)

        grp_notebook = QGroupBox("📒 Quaderno di Campagna")
        gn = QVBoxLayout(grp_notebook)
        gn.setSpacing(10)

        self.lbl_notebook_field = QLabel("Campo attivo: -")
        self.lbl_notebook_field.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")
        gn.addWidget(self.lbl_notebook_field)

        placeholder_frame = QFrame()
        placeholder_frame.setStyleSheet(
            f"background-color: {COLOR_INPUT_DARK}; "
            "border: 1px dashed #264032; "
            "border-radius: 10px;"
        )
        pl = QVBoxLayout(placeholder_frame)
        pl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pl.setSpacing(8)

        lbl_nb_title = QLabel("📒 Modulo Quaderno di Campagna")
        lbl_nb_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_nb_title.setStyleSheet(f"color: {COLOR_PASS_MINT}; font-size: 14px; font-weight: bold; border: none;")
        pl.addWidget(lbl_nb_title)

        lbl_nb_sub = QLabel(
            "Area predisposta per la registrazione colturale,\n"
            "trattamenti, concimazioni e note agronomiche\n"
            "del campo selezionato.\n\n"
            "(Struttura dettagliata da definire)"
        )
        lbl_nb_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_nb_sub.setWordWrap(True)
        lbl_nb_sub.setStyleSheet("color: #9CA3AF; font-size: 12px; border: none;")
        pl.addWidget(lbl_nb_sub)

        gn.addWidget(placeholder_frame, 1)
        rl.addWidget(grp_notebook)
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
            self.main_splitter.setSizes([int(w * 0.23), int(w * 0.50), int(w * 0.27)])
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
            is_classic = (
                entry.get("mode_type") == "HEADLAND_WORK"
                or "Classica" in entry.get("work", "")
                or "Capezzagna" in entry.get("work", "")
            )
            if is_classic and entry.get("tractor") == tractor_name and entry.get("tool") == tool_label:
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
        for item in hist:
            work_lbl = item.get("work", "")
            mtype = item.get("mode_type", "")

            tool_lbl = item.get("tool", "")
            tool_w = 6.0
            for t_k, t_v in self.tools_db.items():
                if f"{t_k} ({t_v['width']}m)" == tool_lbl or t_k in tool_lbl:
                    tool_w = t_v["width"]
                    break

            needs_kin = (
                (float(item.get("climb_m", 0.0)) <= 0.0 and f_data.get("relief", 0.0) > 0.01)
                or int(item.get("turns_count", 0)) <= 0
                or float(item.get("distance_m", 0.0)) <= 0.0
            )
            if needs_kin:
                if mtype == "HEADLAND_WORK" or "Classica" in work_lbl or "Capezzagna" in work_lbl:
                    d_est, c_est, t_est, _ = RouteAdvisorEngine.compute_classic_kinematics(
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

            if mtype == "HEADLAND_WORK" or "Classica" in work_lbl or "Capezzagna" in work_lbl:
                item["saved"] = "0.0 L"
                continue

            try:
                actual_fuel = float(str(item.get("fuel", "0.0")).replace("L", "").strip())
            except ValueError:
                item["saved"] = "0.0 L"
                continue

            trac = item.get("tractor", "")
            cons_lh = self.tractors_db.get(trac, {}).get("consumption_lh", 18.0)

            classic_ref = self._get_classic_baseline_fuel(f_data, trac, tool_lbl, tool_w, cons_lh)
            saved_l = round(max(0.0, classic_ref - actual_fuel), 1)
            item["saved"] = f"{saved_l:.1f} L"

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

                tool_w = self.tools_db[chosen_tool]["width"] if chosen_tool in self.tools_db else 6.0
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

                f_data["history"].append({
                    "date": pkt.get("timestamp", "-"),
                    "work": f"{work_name} ({tag})",
                    "mode_type": ptype,
                    "tractor": chosen_trac or "-",
                    "tool": tool_label,
                    "distance_m": actual_dist_m,
                    "turns_count": turns_recorded,
                    "climb_m": climb_recorded,
                    "fuel": f"{fuel:.1f} L",
                    "saved": "0.0 L",
                })

                self._recalculate_all_history_savings(f_data)

                if ptype == "FIRST_WORK_SURVEY":
                    self.lbl_conn_status.setText(
                        f"✅ Giro 2 scaricato: rilevati {len(f_data['obstacles'])} ostacoli + 3D -> Passate Consigliate aggiornate su Ottimizzazione 3D!"
                    )
                    self.lbl_conn_status.setStyleSheet(f"color: {COLOR_PASS_CYAN}; font-weight: bold;")
                elif ptype == "HEADLAND_WORK":
                    self.lbl_conn_status.setText(f"🔄 Registrata lavorazione classica (capezzagna) su '{fname}'.")
                    self.lbl_conn_status.setStyleSheet("color: #C084FC; font-weight: bold;")
                else:
                    self.lbl_conn_status.setText(f"🏆 Giro 3 scaricato: lavorazione ottimizzata 3D completata su '{fname}'.")
                    self.lbl_conn_status.setStyleSheet(f"color: {COLOR_PASS_MINT}; font-weight: bold;")

            self.combo_fields.setCurrentText(fname)
            self.save_data()
            self.recalculate_advised_routes()
            if self.history_expanded:
                self.toggle_expand_history()
            self.tabs.setCurrentIndex(1)

        self._process_next_packet()

    def recalculate_advised_routes(self):
        fname = self.combo_fields.currentText()
        if not fname or fname not in self.fields_db:
            self.canvas_global.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.canvas_single.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.table_history.setRowCount(0)
            self.lbl_notebook_field.setText("Campo attivo: -")
            return

        f_data = self.fields_db[fname]
        obstacles = f_data.get("obstacles", [])
        relief = f_data.get("relief", 0.0)

        tool_key = self.combo_tools.currentData()
        width = self.tools_db[tool_key]["width"] if tool_key in self.tools_db else 6.0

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

        self.lbl_metrics.setText(
            f"Tracciato: {total_m:.0f} m  |  Svolte: {turns_cnt}  |  Dislivello: +{total_climb:.0f} m  |  Stima: {fuel:.1f} L"
        )
        self.lbl_notebook_field.setText(f"Campo attivo: {fname} ({f_data['poly'].area / 10000.0:.2f} ha)")

        self.canvas_global.update_view(self.fields_db, fname, advised_paths, trajectory, width, 0.0)
        self.canvas_single.update_view(self.fields_db, fname, advised_paths, trajectory, width, relief)
        self.update_history_table(fname)

    def update_camera(self):
        self.canvas_single.set_camera_angles(self.slider_tilt.value(), self.slider_yaw.value())

    # --------------------------------------------------------------------------
    # STORICO ALLARGABILE CON INDICATORE SVOLTE E COLONNA RISPARMIO COMPATTA
    # --------------------------------------------------------------------------
    def setup_history_tab(self):
        layout = QVBoxLayout(self.tab_history)
        layout.setContentsMargins(6, 6, 6, 6)

        grp_hist = QGroupBox("📋 Registro Storico Lavorazioni")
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
            "Interventi: 0 | Distanza: 0 m | Svolte: 0 | Dislivello: +0 m | Carburante: 0.0 L | Risparmio: 0.0 L"
        )
        self.lbl_hist_stats.setStyleSheet(
            f"color: {COLOR_PASS_MINT}; font-weight: bold; background-color: {COLOR_INPUT_DARK}; "
            f"padding: 7px 10px; border-radius: 6px; border: 1px solid #223B2D;"
        )
        self.lbl_hist_stats.setWordWrap(True)
        gh.addWidget(self.lbl_hist_stats)

        self.table_history = QTableWidget(0, 9)
        self.table_history.setHorizontalHeaderLabels(
            ["Data", "Lavorazione", "Trattore", "Attrezzo", "Percorso", "Svolte", "Dislivello", "Litri", "Risparmio"]
        )
        hh = self.table_history.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hh.setStretchLastSection(False)
        hh.setMinimumSectionSize(62)

        self.table_history.setColumnWidth(0, 115)
        self.table_history.setColumnWidth(1, 230)
        self.table_history.setColumnWidth(2, 135)
        self.table_history.setColumnWidth(3, 145)
        self.table_history.setColumnWidth(4, 80)
        self.table_history.setColumnWidth(5, 64)
        self.table_history.setColumnWidth(6, 80)
        self.table_history.setColumnWidth(7, 68)
        self.table_history.setColumnWidth(8, 76)

        self.table_history.setWordWrap(True)
        self.table_history.verticalHeader().setVisible(False)
        self.table_history.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table_history.setAlternatingRowColors(True)
        self.table_history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_history.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        gh.addWidget(self.table_history)

        layout.addWidget(grp_hist)

    def update_history_table(self, fname):
        f_data = self.fields_db[fname]
        self._recalculate_all_history_savings(f_data)
        hist = f_data["history"]

        self.table_history.setRowCount(0)
        tot_l = 0.0
        tot_saved = 0.0
        tot_dist = 0.0
        tot_climb = 0.0
        tot_turns = 0

        for r, item in enumerate(reversed(hist)):
            self.table_history.insertRow(r)
            ftxt = item.get("fuel", "0.0 L")
            try:
                tot_l += float(ftxt.replace("L", "").strip())
            except ValueError:
                pass

            try:
                saved_val = float(str(item.get("saved", "0.0")).replace("L", "").replace("+", "").strip())
            except ValueError:
                saved_val = 0.0

            dist_val = float(item.get("distance_m", 0.0))
            climb_val = float(item.get("climb_m", 0.0))
            turns_val = int(item.get("turns_count", 0))

            tot_dist += dist_val
            tot_climb += climb_val
            tot_saved += saved_val
            tot_turns += turns_val

            saved_txt = f"+{saved_val:.1f} L" if saved_val > 0.0 else "0.0 L"
            dist_txt = f"{dist_val:.0f} m" if dist_val > 0.0 else "-"
            turns_txt = f"{turns_val}" if turns_val > 0 else "0"
            climb_txt = f"+{climb_val:.0f} m" if climb_val > 0.0 else "0 m"

            self.table_history.setItem(r, 0, QTableWidgetItem(item.get("date", "-")))
            self.table_history.setItem(r, 1, QTableWidgetItem(item.get("work", "-")))
            self.table_history.setItem(r, 2, QTableWidgetItem(item.get("tractor", "-")))
            self.table_history.setItem(r, 3, QTableWidgetItem(item.get("tool", "-")))

            di = QTableWidgetItem(dist_txt)
            di.setForeground(QBrush(QColor("#E5E7EB")))
            self.table_history.setItem(r, 4, di)

            ti = QTableWidgetItem(turns_txt)
            ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            ti.setForeground(QBrush(QColor("#38BDF8" if turns_val > 0 else "#9CA3AF")))
            self.table_history.setItem(r, 5, ti)

            ci = QTableWidgetItem(climb_txt)
            ci.setForeground(QBrush(QColor("#FACC15" if climb_val > 0.0 else "#9CA3AF")))
            self.table_history.setItem(r, 6, ci)

            fi = QTableWidgetItem(ftxt)
            fi.setForeground(QBrush(QColor(COLOR_PASS_CYAN)))
            self.table_history.setItem(r, 7, fi)

            si = QTableWidgetItem(saved_txt)
            si.setForeground(QBrush(QColor(COLOR_LEAF_GREEN if saved_val > 0.0 else "#9CA3AF")))
            f_bold = si.font()
            f_bold.setBold(saved_val > 0.0)
            si.setFont(f_bold)
            self.table_history.setItem(r, 8, si)

        self.table_history.resizeRowsToContents()
        self.lbl_hist_title.setText(f"Campo: {fname}")
        self.lbl_hist_stats.setText(
            f"Interventi: {len(hist)}  |  Distanza: {tot_dist:.0f} m  |  Svolte: {tot_turns}  |  "
            f"Dislivello: +{tot_climb:.0f} m  |  Carburante: {tot_l:.1f} L  |  Risparmio: +{tot_saved:.1f} L"
        )

    def clear_history(self):
        fname = self.combo_fields.currentText()
        if fname in self.fields_db and self.fields_db[fname]["history"]:
            if QMessageBox.question(self, "Conferma", f"Azzerare lo storico di '{fname}'?") == QMessageBox.StandardButton.Yes:
                self.fields_db[fname]["history"] = []
                self.save_data()
                self.update_history_table(fname)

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

        a_form = QHBoxLayout()
        self.d_tool_name = QLineEdit()
        self.d_tool_name.setPlaceholderText("Nome Attrezzo...")
        self.d_tool_w = QDoubleSpinBox()
        self.d_tool_w.setRange(0.5, 50.0)
        self.d_tool_w.setValue(6.0)
        self.d_tool_w.setSuffix(" m")
        btn_a = QPushButton("➕ Aggiungi Attrezzo")
        btn_a.setStyleSheet(f"background-color: {COLOR_EMERALD_NEON}; color: #04120A; font-weight: bold;")
        btn_a.clicked.connect(self.add_tool)
        a_form.addWidget(self.d_tool_name, 1)
        a_form.addWidget(self.d_tool_w)
        a_form.addWidget(btn_a)
        bl.addLayout(a_form)

        self.table_tools = QTableWidget(0, 3)
        self.table_tools.setHorizontalHeaderLabels(["Attrezzo", "Larghezza", "Azioni"])
        ah = self.table_tools.horizontalHeader()
        ah.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        ah.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ah.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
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
            self.tools_db[n] = {"width": self.d_tool_w.value()}
            self.d_tool_name.clear()
            self.update_tools_combo()
            self.refresh_tools_table()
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
            self.table_tools.setItem(r, 0, QTableWidgetItem(k))
            self.table_tools.setItem(r, 1, QTableWidgetItem(f"{v['width']} m"))
            b = QPushButton("🗑️")
            b.setFixedWidth(36)
            b.setStyleSheet("background-color: #7F1D1D; border: 1px solid #DC2626; color: white;")
            b.clicked.connect(lambda _, name=k: self.del_tool(name))
            self.table_tools.setCellWidget(r, 2, b)

    def del_tool(self, name):
        if QMessageBox.question(self, "Conferma", f"Eliminare '{name}'?") == QMessageBox.StandardButton.Yes:
            del self.tools_db[name]
            self.update_tools_combo()
            self.refresh_tools_table()
            self.save_data()

    def save_data(self):
        f_out = {}
        for k, v in self.fields_db.items():
            f_out[k] = {
                "coords_utm": list(v["poly"].exterior.coords),
                "history": v["history"],
                "obstacles": v.get("obstacles", []),
                "relief": v.get("relief", 0.0),
            }
        with open(SAVE_FILE, "w") as f:
            json.dump({"fields": f_out, "tools": self.tools_db, "tractors": self.tractors_db}, f, indent=2)

    def load_data(self):
        def_tools = {
            "Barra Diserbo Gaspardo": {"width": 6.0},
            "Seminatrice Maschio": {"width": 4.5},
            "Aratro 3 Vomeri": {"width": 3.0},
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
                fdb[k] = {
                    "poly": Polygon(v["coords_utm"]),
                    "history": v.get("history", []),
                    "obstacles": v.get("obstacles", []),
                    "relief": v.get("relief", 0.0),
                }
            return fdb, raw.get("tools", def_tools), raw.get("tractors", def_trac)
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
        QLineEdit, QComboBox, QDoubleSpinBox {{ background-color: {COLOR_INPUT_DARK}; border: 1px solid #264032; border-radius: 6px; padding: 5px 8px; color: white; }}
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