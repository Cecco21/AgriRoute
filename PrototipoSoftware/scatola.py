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
from shapely.ops import nearest_points, unary_union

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


class WorldPhysics:
    """Simula il mondo reale (ostacoli fisici + rilievo altimetrico 3D) e il comportamento del trattore."""

    @staticmethod
    def get_elevation(x, y, relief_scale=1.35):
        if relief_scale <= 0.01:
            return 0.0
        z = (
            12.0 * math.sin(x * 0.008) * math.cos(y * 0.008)
            + 6.5 * math.sin((x + y) * 0.015)
            + 3.0 * math.cos(x * 0.025 - y * 0.02)
        )
        return (z + 18.0) * relief_scale

    @staticmethod
    def analyze_kinematics(pts_xy, relief_scale):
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
            prev_z = WorldPhysics.get_elevation(pts_xy[0][0], pts_xy[0][1], relief_scale)
            for x, y in pts_xy[1:]:
                z = WorldPhysics.get_elevation(x, y, relief_scale)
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
    def _energy_score(dist_m, climb_m, turns_count, turn_angle_deg, mode_type="OPTIMIZED_WORK_3D"):
        if dist_m <= 0.0:
            return float("inf")
        if mode_type == "OPTIMIZED_WORK_3D":
            avg_speed_kmh, sec_per_turn, deg_factor = 8.4, 7.5, 0.035
        elif mode_type == "FIRST_WORK_SURVEY":
            avg_speed_kmh, sec_per_turn, deg_factor = 7.7, 11.5, 0.055
        else:
            avg_speed_kmh, sec_per_turn, deg_factor = 7.5, 14.0, 0.065

        work_hours = (dist_m / 1000.0) / avg_speed_kmh
        turn_hours = ((turns_count * sec_per_turn) + (turn_angle_deg * deg_factor)) / 3600.0
        slope_multiplier = 1.0 + ((climb_m / max(dist_m, 1.0)) * 3.2)
        return (work_hours + turn_hours) * 18.0 * slope_multiplier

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
    def _build_free_area(safe_poly, obstacles=None, width=5.0, extra_buffer=1.2):
        if not obstacles:
            return safe_poly
        discs = [Point(o["x"], o["y"]).buffer(o["radius"] + (width / 2.0) + extra_buffer) for o in obstacles]
        no_go_union = unary_union(discs)
        free_area = safe_poly.difference(no_go_union)
        if free_area.is_empty or free_area.area < 10.0:
            return safe_poly
        return free_area

    @staticmethod
    def _clamp_inside(pt_arr, safe_poly, free_area=None):
        p_chk = Point(float(pt_arr[0]), float(pt_arr[1]))
        if free_area is not None and not free_area.covers(p_chk):
            _, snapped = nearest_points(p_chk, free_area)
            p_chk = snapped
        if not safe_poly.covers(p_chk):
            _, snapped = nearest_points(p_chk, safe_poly)
            p_chk = snapped
        return np.array([float(p_chk.x), float(p_chk.y)], dtype=float)

    @staticmethod
    def _connect_waypoints_inside(waypoints, safe_poly, obstacles=None, width=5.0, blind_evasion=False):
        if not waypoints:
            return []

        extra_buf = 2.6 if blind_evasion else 1.2
        free_area = WorldPhysics._build_free_area(safe_poly, obstacles=obstacles, width=width, extra_buffer=extra_buf)
        ring = safe_poly.exterior
        ring_len = ring.length
        dense_pts = [waypoints[0]]

        def avoid_obstacles(pt_xy):
            adj = np.array([pt_xy[0], pt_xy[1]], dtype=float)
            return WorldPhysics._clamp_inside(adj, safe_poly, free_area)

        for i in range(len(waypoints) - 1):
            p1 = waypoints[i]
            p2 = waypoints[i + 1]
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
    def generate_world_obstacles(poly):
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
        inset = WorldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        coords = list(inset.exterior.coords)
        waypoints = [(float(x), float(y)) for x, y in coords]
        return WorldPhysics._connect_waypoints_inside(waypoints, inset, obstacles=None, width=width)

    @staticmethod
    def build_headland_trajectory(poly, width=5.0, obstacles=None):
        """Riferimento Classico (2 giri capezzagna + passate sequenziali) senza tagliare il campo in diagonale."""
        safe_poly = WorldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        free_area = WorldPhysics._build_free_area(safe_poly, obstacles=obstacles, width=width)
        dense_pts = []

        for ring_idx in range(2):
            ring_poly = poly.buffer(-width * (ring_idx + 0.5) - 2.5)
            if ring_poly.is_empty:
                continue
            polys = [ring_poly] if isinstance(ring_poly, Polygon) else list(ring_poly.geoms)
            for p in polys:
                if isinstance(p, Polygon) and not p.is_empty:
                    ring_wps = []
                    for x, y in p.exterior.coords:
                        pt = WorldPhysics._clamp_inside(np.array([x, y], dtype=float), safe_poly, free_area)
                        ring_wps.append((float(pt[0]), float(pt[1])))
                    if ring_wps:
                        if dense_pts:
                            bridge = WorldPhysics._connect_waypoints_inside(
                                [dense_pts[-1], ring_wps[0]], safe_poly, obstacles=obstacles, width=width
                            )
                            dense_pts.extend(bridge[1:])
                        seg_pts = WorldPhysics._connect_waypoints_inside(
                            ring_wps, safe_poly, obstacles=obstacles, width=width
                        )
                        dense_pts.extend(seg_pts[1:] if dense_pts else seg_pts)

        inner_poly = poly.buffer(-width * 2.0 - 2.5)
        if inner_poly.is_empty:
            return dense_pts
        if not isinstance(inner_poly, Polygon):
            inner_poly = max(inner_poly.geoms, key=lambda g: g.area)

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
                pt = WorldPhysics._clamp_inside(np.array([x, y], dtype=float), inner_poly, free_area)
                inner_wps.append((float(pt[0]), float(pt[1])))
                last_pt = pt

        if inner_wps:
            if dense_pts:
                entry_bridge = WorldPhysics._connect_segments_along_boundary(
                    [dense_pts[-1], inner_wps[0]], inner_poly, obstacles=obstacles, width=width
                ) if hasattr(WorldPhysics, "_connect_segments_along_boundary") else WorldPhysics._connect_waypoints_inside(
                    [dense_pts[-1], inner_wps[0]], inner_poly, obstacles=obstacles, width=width
                )
                dense_pts.extend(entry_bridge[1:])
            inner_dense = WorldPhysics._connect_waypoints_inside(
                inner_wps, inner_poly, obstacles=obstacles, width=width
            )
            dense_pts.extend(inner_dense[1:] if dense_pts else inner_dense)

        return dense_pts

    @staticmethod
    def _rows_for_angle(safe_poly, width, angle_rad):
        centroid = safe_poly.centroid
        rot_poly = rotate(safe_poly, -angle_rad, use_radians=True, origin=centroid)
        minx, miny, maxx, maxy = rot_poly.bounds
        y_coords = np.arange(miny + width * 0.25, maxy, width)
        if len(y_coords) == 0:
            y_coords = np.array([(miny + maxy) / 2.0])

        swaths_by_row = []
        for y in y_coords:
            inter = rot_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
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
    def build_alternating_trajectory(poly, width=5.0, obstacles=None, relief_scale=1.35, full_3d_optimized=False):
        """
        Genera le traiettorie alterne (1,3,5... / ...6,4,2) con lo stesso identico algoritmo di agriRoute5.py:
        - Se full_3d_optimized=False (Giro 2): calcola il percorso ottimizzato base (senza ostacoli) e aggira
          eventuali ostacoli incontrati in campo rilevandoli.
        - Se full_3d_optimized=True (Giro 3): coincide al centimetro con le passate consigliate 3D + ostacoli.
        """
        safe_poly = WorldPhysics._get_safe_inner_poly(poly, (width / 2.0) + 2.5)
        free_area = WorldPhysics._build_free_area(
            safe_poly, obstacles=obstacles, width=width, extra_buffer=(1.2 if full_3d_optimized else 2.6)
        )

        min_rect = safe_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        base_angle_rad = float(np.arctan2(longest_vec[1], longest_vec[0]))

        def simulate_rows_cost(angle_candidate, is_blind):
            rows = WorldPhysics._rows_for_angle(safe_poly, width, angle_candidate)
            if not rows:
                return float("inf"), []
            sel_rows = rows[0::2] + rows[1::2][::-1]
            wps = []
            l_pt = None
            for r_lines in sel_rows:
                if l_pt is not None:
                    sf = np.array(r_lines[0].coords[0])
                    el = np.array(r_lines[-1].coords[-1])
                    if np.linalg.norm(el - l_pt) < np.linalg.norm(sf - l_pt):
                        r_lines = [LineString(list(seg.coords)[::-1]) for seg in reversed(r_lines)]
                for seg in r_lines:
                    for x, y in seg.coords:
                        pt = WorldPhysics._clamp_inside(np.array([x, y], dtype=float), safe_poly, free_area)
                        wps.append((float(pt[0]), float(pt[1])))
                        l_pt = pt
            traj_pts = WorldPhysics._connect_waypoints_inside(
                wps, safe_poly, obstacles=obstacles, width=width, blind_evasion=is_blind
            )
            if len(traj_pts) < 2:
                return float("inf"), traj_pts
            d_m, c_m, t_cnt, t_deg = WorldPhysics.analyze_kinematics(traj_pts, relief_scale)
            mode_tag = "FIRST_WORK_SURVEY" if is_blind else "OPTIMIZED_WORK_3D"
            eff_cost = WorldPhysics._energy_score(d_m, c_m, t_cnt, t_deg, mode_type=mode_tag)
            return eff_cost, traj_pts

        if not full_3d_optimized:
            _, traj = simulate_rows_cost(base_angle_rad, is_blind=True)
            return traj

        best_cost = float("inf")
        best_traj = []
        for deg_off in range(-45, 50, 15):
            cand_ang = base_angle_rad + math.radians(deg_off)
            cost, traj_cand = simulate_rows_cost(cand_ang, is_blind=False)
            if cost < best_cost:
                best_cost = cost
                best_traj = traj_cand
        return best_traj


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
        self.setWindowTitle("📡 SCATOLA MAGNETICA ESP32 — Simulatore Mondo Reale & Sensore Passivo")
        self.resize(1060, 660)

        self.virtual_fields = self._load_virtual_fields()
        self.random_counter = len(self.virtual_fields)
        self.flash_queue = self._load_flash()
        self.current_sim_payload = None

        main_w = QWidget()
        self.setCentralWidget(main_w)
        layout = QHBoxLayout(main_w)

        left = QVBoxLayout()
        left.setSpacing(8)

        grp_cfg = QGroupBox("1. Mondo Reale (Campi & Ostacoli Esistenti)")
        gl = QVBoxLayout(grp_cfg)

        gl.addWidget(QLabel("Campo nel mondo reale:"))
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

        self.btn_random_field = QPushButton("🎲 Genera Nuovo Campo nel Mondo")
        self.btn_random_field.setStyleSheet("background-color: #0284C7; color: white; font-weight: bold; padding: 6px 10px; border: none;")
        self.btn_random_field.clicked.connect(self.generate_random_field)
        gl.addWidget(self.btn_random_field)

        lbl_passive = QLabel(
            "🌍 Simulazione Mondo: I campi e gli ostacoli rossi esistono già nella realtà, "
            "ma l'App AgriRoute li scopre progressivamente man mano che esegui i 3 giri."
        )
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

        grp_ops = QGroupBox("2. Sequenza di Apprendimento (3 Giri)")
        go = QVBoxLayout(grp_ops)

        self.btn_perim = QPushButton("1️⃣ Giro 1: Mappa Perimetro (Invia solo Confine)")
        self.btn_perim.setStyleSheet("background-color: #00F0FF; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_perim.clicked.connect(self.run_perimeter)
        go.addWidget(self.btn_perim)

        self.btn_unopt = QPushButton("2️⃣ Giro 2: Lavora Passate Base (1,3,5) + Rileva Ostacoli/3D")
        self.btn_unopt.setStyleSheet("background-color: #10B981; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_unopt.clicked.connect(self.run_first_work_survey)
        go.addWidget(self.btn_unopt)

        self.btn_opt = QPushButton("3️⃣ Giro 3: Lavora Ottimizzata 3D (Ostacoli + Pendenze Note)")
        self.btn_opt.setStyleSheet("background-color: #38BDF8; color: #05100A; font-weight: bold; padding: 8px; border: none;")
        self.btn_opt.clicked.connect(self.run_optimized_3d)
        go.addWidget(self.btn_opt)

        self.btn_headland = QPushButton("🔄 Riferimento Classico (2 Giri Capezzagna + Sequenziali)")
        self.btn_headland.setStyleSheet("background-color: #A855F7; color: white; font-weight: bold; padding: 7px; border: none;")
        self.btn_headland.clicked.connect(self.run_headland_classic)
        go.addWidget(self.btn_headland)

        left.addWidget(grp_ops)

        grp_mem = QGroupBox("3. Memoria Flash ESP32 & Wi-Fi Casa")
        gm = QVBoxLayout(grp_mem)

        self.list_flash = QListWidget()
        gm.addWidget(self.list_flash)

        self.btn_send_home = QPushButton("🏠 Rientra in Azienda (Scarica Dati in AgriRoute)")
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
            "Campo Nord - Podere": {"poly": f1, "obstacles": WorldPhysics.generate_world_obstacles(f1), "relief": 1.35},
            "Campo Est - Le Vigne": {"poly": f2, "obstacles": WorldPhysics.generate_world_obstacles(f2), "relief": 1.45},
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
            f"Sei sicuro di voler eliminare '{fname}'?",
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
            "obstacles": WorldPhysics.generate_world_obstacles(poly),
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
        traj = WorldPhysics.build_perimeter_trajectory(finfo["poly"], 5.0)

        self.current_sim_payload = {
            "packet_type": "PERIMETER",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, finfo["obstacles"], "#00F0FF")

    def run_first_work_survey(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        relief = finfo["relief"]
        traj = WorldPhysics.build_alternating_trajectory(
            finfo["poly"], 5.0, obstacles=obs, relief_scale=relief, full_3d_optimized=False
        )
        dist_m, climb_m, turns_cnt, turn_deg = WorldPhysics.analyze_kinematics(traj, relief)

        self.current_sim_payload = {
            "packet_type": "FIRST_WORK_SURVEY",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": relief,
            "ref_width": 5.0,
            "distance_m": dist_m,
            "climb_m": climb_m,
            "turns_count": turns_cnt,
            "turn_angle_deg": turn_deg,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#10B981")

    def run_optimized_3d(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        relief = finfo["relief"]
        traj = WorldPhysics.build_alternating_trajectory(
            finfo["poly"], 5.0, obstacles=obs, relief_scale=relief, full_3d_optimized=True
        )
        dist_m, climb_m, turns_cnt, turn_deg = WorldPhysics.analyze_kinematics(traj, relief)

        self.current_sim_payload = {
            "packet_type": "OPTIMIZED_WORK_3D",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": relief,
            "ref_width": 5.0,
            "distance_m": dist_m,
            "climb_m": climb_m,
            "turns_count": turns_cnt,
            "turn_angle_deg": turn_deg,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#38BDF8")

    def run_headland_classic(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        obs = finfo["obstacles"]
        relief = finfo["relief"]
        traj = WorldPhysics.build_headland_trajectory(finfo["poly"], 5.0, obstacles=obs)
        dist_m, climb_m, turns_cnt, turn_deg = WorldPhysics.analyze_kinematics(traj, relief)

        self.current_sim_payload = {
            "packet_type": "HEADLAND_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": relief,
            "ref_width": 5.0,
            "distance_m": dist_m,
            "climb_m": climb_m,
            "turns_count": turns_cnt,
            "turn_angle_deg": turn_deg,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#C084FC")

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
            f"📡 {sent_count} pacchetti inviati ad AgriRoute!\nAssocia veicolo e attrezzo nell'App.",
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
                self.list_flash.addItem(f"1️⃣ [GIRO 1 - PERIMETRO] {fname}")
            elif ptype == "FIRST_WORK_SURVEY":
                self.list_flash.addItem(
                    f"2️⃣ [GIRO 2 - RILIEVO] {fname} ({pkt.get('distance_m', 0):.0f} m, +{pkt.get('climb_m', 0):.0f} m disl.)"
                )
            elif ptype == "OPTIMIZED_WORK_3D":
                self.list_flash.addItem(
                    f"3️⃣ [GIRO 3 - OTTIMIZZATA 3D] {fname} ({pkt.get('distance_m', 0):.0f} m, +{pkt.get('climb_m', 0):.0f} m disl.)"
                )
            else:
                self.list_flash.addItem(
                    f"🔄 [CLASSICA CAPEZZAGNA] {fname} ({pkt.get('distance_m', 0):.0f} m, +{pkt.get('climb_m', 0):.0f} m disl.)"
                )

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