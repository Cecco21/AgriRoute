import sys
import json
import socket
import os
import math
import numpy as np
from shapely.geometry import Polygon, LineString, MultiLineString, Point
from shapely.affinity import rotate

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal, QRectF
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPolygonF, QPixmap, QIcon, QFont
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QDoubleSpinBox, QLineEdit, QSlider, QPushButton, QGroupBox,
    QTabWidget, QInputDialog, QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox,
    QAbstractItemView, QSplitter, QScrollArea, QFrame, QDialog, QFormLayout, QDialogButtonBox
)

SAVE_FILE = "azienda_agricola.json"
APP_SYNC_PORT = 5055      # Porta in ascolto dei pacchetti dalla ESP32
ESP_COMMAND_PORT = 5056   # Porta per inviare comando "SYNC_NOW" alla ESP32

COLOR_LEAF_GREEN = "#68A338"
COLOR_FOREST_DARK = "#384E3E"
COLOR_BG_DARK = "#121A14"
COLOR_PANEL_DARK = "#1B261E"
COLOR_INPUT_DARK = "#0E1410"
COLOR_AGRI_YELLOW = "#FFDE00"
COLOR_ESP_CYAN = "#06B6D4"
COLOR_ESP_ORANGE = "#F97316"


class AssignMachineryDialog(QDialog):
    """Finestra che compare allo scarico dati ESP32 per associare veicolo, attrezzo e lavorazione."""
    def __init__(self, pkt, tractors_db, tools_db, default_tractor=None, default_tool=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📥 Dati Ricevuti da Scatola ESP32 — Associa Mezzi")
        self.setMinimumWidth(420)

        ptype = pkt.get("packet_type")
        fname = pkt.get("field_name", "Campo")
        ts = pkt.get("timestamp", "-")
        is_opt = (ptype == "OPTIMIZED_WORK")

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl_info = QLabel(
            f"<b>Campo rilevato:</b> {fname}<br>"
            f"<b>Tipo traccia ESP32:</b> {'Ottimizzata 3D' if is_opt else 'Non Ottimizzata (+ Rilievo Ostacoli/3D)'}<br>"
            f"<b>Data/Ora registrazione:</b> {ts}<br><br>"
            "Seleziona il trattore e l'attrezzo che hai usato in campo per calcolare il consumo e registrare l'intervento:"
        )
        lbl_info.setWordWrap(True)
        lbl_info.setStyleSheet(f"color: #F3F4F6; background-color: {COLOR_PANEL_DARK}; padding: 10px; border-radius: 6px;")
        layout.addWidget(lbl_info)

        form = QFormLayout()
        self.input_work = QLineEdit("Lavorazione Ottimizzata" if is_opt else "Lavorazione Standard")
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
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("✅ Conferma e Salva nello Storico")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setStyleSheet(
            f"background-color: {COLOR_LEAF_GREEN}; color: white; font-weight: bold; padding: 7px 14px;"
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

        painter.setBrush(QBrush(QColor(14, 20, 16, 235)))
        painter.setPen(QPen(QColor(COLOR_ESP_ORANGE), 2))
        painter.drawRoundedRect(rect, 12, 12)

        cx, cy = bx + 44, by + box_h / 2.0
        r = 18
        srect = QRectF(cx - r, cy - r, r * 2, r * 2)
        painter.setPen(QPen(QColor(56, 78, 62, 120), 4))
        painter.drawEllipse(srect)
        painter.setPen(QPen(QColor(COLOR_ESP_ORANGE), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawArc(srect, -self.angle * 16, 110 * 16)

        painter.setPen(QPen(QColor("#FFFFFF")))
        f1 = QFont()
        f1.setBold(True)
        f1.setPointSize(10)
        painter.setFont(f1)
        painter.drawText(QRectF(bx + 76, by + 12, box_w - 86, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.status_text)

        painter.setPen(QPen(QColor(COLOR_ESP_CYAN)))
        f2 = QFont()
        f2.setPointSize(9)
        painter.setFont(f2)
        painter.drawText(QRectF(bx + 76, by + 38, box_w - 86, 38), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, self.sub_text)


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
    def compute_advised_passes(field_poly, working_width, obstacles=None, relief_scale=0.0):
        centroid = field_poly.centroid
        min_rect = field_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)

        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        angle_rad = np.arctan2(longest_vec[1], longest_vec[0])

        rotated_poly = rotate(field_poly, -angle_rad, use_radians=True, origin=centroid)
        if rotated_poly.is_empty:
            return [], [], 0.0, 0.0

        minx, miny, maxx, maxy = rotated_poly.bounds
        y_coords = np.arange(miny + working_width / 2.0, maxy, working_width)
        swaths_rot = []

        for y in y_coords:
            inter = rotated_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
            if isinstance(inter, LineString) and not inter.is_empty:
                swaths_rot.append(inter)
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    if not g.is_empty:
                        swaths_rot.append(g)

        raw_swaths = [rotate(s, angle_rad, use_radians=True, origin=centroid) for s in swaths_rot]

        even_swaths = raw_swaths[0::2]
        odd_swaths = raw_swaths[1::2]
        ordered_swaths = []
        for i, line in enumerate(even_swaths + odd_swaths):
            c = list(line.coords)
            ordered_swaths.append(c[::-1] if i % 2 == 1 else c)

        advised_paths = []
        trajectory = []
        total_meters = 0.0
        total_climb = 0.0

        for coords in ordered_swaths:
            if len(coords) < 2:
                continue

            path_3d = []
            for k in range(len(coords) - 1):
                p1, p2 = np.array(coords[k]), np.array(coords[k + 1])
                dist = np.linalg.norm(p2 - p1)
                steps = max(int(dist / 0.8), 4)
                for t in np.linspace(0, 1, steps, endpoint=(k == len(coords) - 2)):
                    pt = (1 - t) * p1 + t * p2
                    adj = np.array([pt[0], pt[1]], dtype=float)

                    if obstacles:
                        for obs in obstacles:
                            oc = np.array([obs["x"], obs["y"]])
                            safe_d = obs["radius"] + (working_width / 2.0) + 1.5
                            vec = adj - oc
                            d_obs = np.linalg.norm(vec)
                            if d_obs < safe_d:
                                push = vec / d_obs if d_obs > 1e-4 else np.array([1.0, 0.0])
                                adj = oc + push * safe_d

                    z = RouteAdvisorEngine.get_elevation(adj[0], adj[1], relief_scale)
                    if path_3d:
                        seg_d = math.hypot(adj[0] - path_3d[-1][0], adj[1] - path_3d[-1][1])
                        total_meters += seg_d
                        dz = z - path_3d[-1][2]
                        if dz > 0:
                            total_climb += dz
                    pt_tuple = (float(adj[0]), float(adj[1]), float(z))
                    path_3d.append(pt_tuple)
                    trajectory.append(np.array(pt_tuple))

            advised_paths.append(path_3d)

        return advised_paths, trajectory, total_meters, total_climb


class MapCanvas(QWidget):
    def __init__(self, is_global_view=False, parent=None):
        super().__init__(parent)
        self.is_global_view = is_global_view
        self.all_fields = {}
        self.active_field_name = None
        self.advised_paths = []
        self.trajectory = []
        self.working_width = 6.0
        self.tilt_deg = 0.0 if is_global_view else 48.0
        self.yaw_deg = 0.0 if is_global_view else -25.0
        self.relief_scale = 0.0

        self.current_step = 0
        self.covered_polygons = []
        self.step_increment = 15
        self.speed_ms = 10
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.advance_preview)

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
        self.all_fields = all_fields
        self.active_field_name = active_name
        self.advised_paths = advised_paths
        self.trajectory = trajectory
        self.working_width = width
        self.relief_scale = 0.0 if self.is_global_view else relief
        self.current_step = 0
        self.covered_polygons = []
        self.timer.stop()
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

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(COLOR_BG_DARK))

        if not self.all_fields:
            painter.setPen(QColor("#9CA3AF"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Nessun campo in memoria.\nAvvia 'scatola_esp32.py', registra un perimetro e premi 'Rientra in Azienda'!",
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
        base_scale = (min(self.width(), self.height()) * 0.72) / span

        yaw_r = math.radians(self.yaw_deg)
        tilt_r = math.radians(self.tilt_deg)
        cos_y, sin_y = math.cos(yaw_r), math.sin(yaw_r)
        cos_t, sin_t = math.cos(tilt_r), math.sin(tilt_r)
        cx_s = self.width() / 2.0
        cy_s = self.height() / 2.0 + (30 if self.tilt_deg > 10 else 0)

        def proj(x, y, z=None):
            if self.is_global_view:
                return QPointF(cx_s + (x - cx_w) * base_scale, cy_s - (y - cy_w) * base_scale)
            if z is None:
                z = RouteAdvisorEngine.get_elevation(x, y, self.relief_scale)
            dx, dy = x - cx_w, y - cy_w
            rx = dx * cos_y - dy * sin_y
            ry = dx * sin_y + dy * cos_y
            return QPointF(cx_s + rx * base_scale, cy_s - (ry * cos_t + z * sin_t * 1.8) * base_scale)

        painter.setPen(QPen(QColor(56, 78, 62, 70), 1))
        for gx in np.linspace(cx_w - span * 0.75, cx_w + span * 0.75, 12):
            pts = [proj(gx, gy, 0.0) for gy in np.linspace(cy_w - span * 0.75, cy_w + span * 0.75, 12)]
            for i in range(len(pts) - 1):
                painter.drawLine(pts[i], pts[i + 1])
        for gy in np.linspace(cy_w - span * 0.75, cy_w + span * 0.75, 12):
            pts = [proj(gx, gy, 0.0) for gx in np.linspace(cx_w - span * 0.75, cx_w + span * 0.75, 12)]
            for i in range(len(pts) - 1):
                painter.drawLine(pts[i], pts[i + 1])

        for name, f_data in self.all_fields.items():
            if not self.is_global_view and name != self.active_field_name:
                continue
            f_rel = 0.0 if self.is_global_view else f_data.get("relief", 0.0)
            poly = f_data["poly"]
            is_act = (name == self.active_field_name)
            pts_3d = [proj(x, y, RouteAdvisorEngine.get_elevation(x, y, f_rel)) for x, y in poly.exterior.coords]

            if not self.is_global_view and self.tilt_deg > 10 and f_rel > 0.05:
                base_pts = [proj(x, y, RouteAdvisorEngine.get_elevation(x, y, f_rel) - 4.0) for x, y in poly.exterior.coords]
                painter.setBrush(QBrush(QColor("#1E1B18")))
                painter.setPen(QPen(QColor("#3E352F"), 1))
                for i in range(len(pts_3d) - 1):
                    painter.drawPolygon(QPolygonF([pts_3d[i], pts_3d[i + 1], base_pts[i + 1], base_pts[i]]))

            fill_c = QColor(COLOR_FOREST_DARK).lighter(120) if is_act else QColor(COLOR_FOREST_DARK)
            fill_c.setAlpha(205)
            painter.setBrush(QBrush(fill_c))
            painter.setPen(QPen(QColor(COLOR_AGRI_YELLOW if is_act else COLOR_LEAF_GREEN), 2.5 if is_act else 1.5))
            painter.drawPolygon(QPolygonF(pts_3d))

            zc = RouteAdvisorEngine.get_elevation(poly.centroid.x, poly.centroid.y, f_rel)
            pc = proj(poly.centroid.x, poly.centroid.y, zc + (4.0 if not self.is_global_view else 0.0))
            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.drawText(int(pc.x() - 60), int(pc.y() - 4), name)
            if self.is_global_view:
                n_obs = len(f_data.get("obstacles", []))
                st_txt = f"{n_obs} ostacoli + 3D" if n_obs > 0 else "Solo perimetro"
                painter.setPen(QPen(QColor(COLOR_AGRI_YELLOW if n_obs > 0 else COLOR_ESP_CYAN)))
                painter.drawText(int(pc.x() - 60), int(pc.y() + 12), f"{poly.area / 10000.0:.2f} ha • {st_txt}")

        if not self.is_global_view and self.advised_paths:
            has_obs = bool(self.all_fields.get(self.active_field_name, {}).get("obstacles"))
            path_col = QColor(COLOR_AGRI_YELLOW) if has_obs else QColor(COLOR_ESP_CYAN)
            painter.setPen(QPen(path_col, 2.0, Qt.PenStyle.SolidLine if has_obs else Qt.PenStyle.DashLine))
            for path_3d in self.advised_paths:
                scr_pts = [proj(px, py, pz) for px, py, pz in path_3d]
                for i in range(len(scr_pts) - 1):
                    painter.drawLine(scr_pts[i], scr_pts[i + 1])

        if not self.is_global_view and self.covered_polygons:
            painter.setBrush(QBrush(QColor(255, 222, 0, 115)))
            painter.setPen(Qt.PenStyle.NoPen)
            for band_3d, _, _ in self.covered_polygons:
                painter.drawPolygon(QPolygonF([proj(pt[0], pt[1], pt[2]) for pt in band_3d]))

        for name, f_data in self.all_fields.items():
            if not self.is_global_view and name != self.active_field_name:
                continue
            f_rel = 0.0 if self.is_global_view else f_data.get("relief", 0.0)
            for obs in f_data.get("obstacles", []):
                ox, oy, r = obs["x"], obs["y"], obs["radius"]
                oz = RouteAdvisorEngine.get_elevation(ox, oy, f_rel)
                sh_pts = [proj(ox + r * math.cos(a), oy + r * math.sin(a), oz) for a in np.linspace(0, 2 * math.pi, 16)]
                painter.setBrush(QBrush(QColor(220, 38, 38, 95)))
                painter.setPen(QPen(QColor("#EF4444"), 1.5, Qt.PenStyle.DashLine))
                painter.drawPolygon(QPolygonF(sh_pts))

                if not self.is_global_view:
                    p_base = proj(ox, oy, oz)
                    otype = obs.get("type", "Albero")
                    if otype == "Albero":
                        p_top = proj(ox, oy, oz + 9.0)
                        painter.setPen(QPen(QColor("#78350F"), 4))
                        painter.drawLine(p_base, proj(ox, oy, oz + 5.0))
                        rad_px = max(8, int(r * base_scale * 0.9))
                        painter.setBrush(QBrush(QColor("#22C55E")))
                        painter.setPen(QPen(QColor("#14532D"), 1.5))
                        painter.drawEllipse(p_top, rad_px, int(rad_px * 0.85))
                    else:
                        p_top = proj(ox, oy, oz + 12.0)
                        painter.setPen(QPen(QColor("#94A3B8"), 3))
                        painter.drawLine(p_base, p_top)

        if not self.is_global_view and self.covered_polygons:
            _, last_pos, direction = self.covered_polygons[-1]
            tx, ty, tz = last_pos[0], last_pos[1], last_pos[2]
            norm_d = direction / (np.linalg.norm(direction) + 1e-6)
            perp_d = np.array([-norm_d[1], norm_d[0]])
            hw = self.working_width / 2.0
            b_left = proj(tx + perp_d[0] * hw, ty + perp_d[1] * hw, tz + 0.8)
            b_right = proj(tx - perp_d[0] * hw, ty - perp_d[1] * hw, tz + 0.8)
            painter.setPen(QPen(QColor(COLOR_AGRI_YELLOW), 3.5))
            painter.drawLine(b_left, b_right)

            p_chassis = proj(tx, ty, tz + 1.2)
            painter.setBrush(QBrush(QColor("#DC2626")))
            painter.setPen(QPen(QColor("#FFFFFF"), 1.5))
            painter.drawEllipse(p_chassis, 9, 7)


class MainAppWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AgriRoute App Casa — Ricezione Scatola ESP32 & Passate Consigliate")
        self.setMinimumSize(1024, 650)

        base_dir = os.path.dirname(os.path.abspath(__file__))
        logo_path = os.path.join(base_dir, "logo.jpeg")
        if os.path.exists(logo_path):
            self.setWindowIcon(QIcon(logo_path))

        self.fields_db, self.tools_db, self.tractors_db = self.load_data()
        self.pending_packets = []
        self.is_processing_dialog = False

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setHandleWidth(5)
        self.setCentralWidget(self.main_splitter)

        # COLONNA 1 (SINISTRA)
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setMinimumWidth(285)

        sidebar = QWidget()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(6, 6, 6, 6)
        side_layout.setSpacing(8)

        logo_box = QWidget()
        logo_box.setStyleSheet(f"background-color: #FFFFFF; border-radius: 8px; border: 2px solid {COLOR_LEAF_GREEN};")
        ll = QVBoxLayout(logo_box)
        lbl_logo = QLabel()
        pix = QPixmap(logo_path)
        if not pix.isNull():
            lbl_logo.setPixmap(pix.scaled(180, 52, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            lbl_logo.setText("AgriRoute")
            lbl_logo.setStyleSheet(f"font-size: 20px; font-weight: bold; color: {COLOR_FOREST_DARK};")
        lbl_logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ll.addWidget(lbl_logo)
        side_layout.addWidget(logo_box)

        grp_esp = QGroupBox("1. Connessione Scatola ESP32")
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
        self.btn_delete.setStyleSheet("background-color: #991B1B; border: 1px solid #DC2626; color: white;")
        self.btn_delete.clicked.connect(self.delete_field)
        field_row.addWidget(self.btn_delete)
        ge.addLayout(field_row)

        self.lbl_conn_status = QLabel("📡 In ascolto Wi-Fi (Porta 5055)...")
        self.lbl_conn_status.setStyleSheet(f"color: {COLOR_ESP_CYAN}; font-weight: bold;")
        self.lbl_conn_status.setWordWrap(True)
        ge.addWidget(self.lbl_conn_status)

        self.btn_pull_esp = QPushButton("📥 Scarica Dati da Scatola ESP32")
        self.btn_pull_esp.setStyleSheet(f"background-color: {COLOR_ESP_ORANGE}; color: white; font-weight: bold; padding: 9px; border: none;")
        self.btn_pull_esp.clicked.connect(self.request_esp32_sync)
        ge.addWidget(self.btn_pull_esp)

        side_layout.addWidget(grp_esp)

        grp_calc = QGroupBox("2. Pianificazione Prossimo Giro")
        gc = QVBoxLayout(grp_calc)

        gc.addWidget(QLabel("Trattore da usare:"))
        self.combo_tractors = QComboBox()
        self.update_tractors_combo()
        self.combo_tractors.currentIndexChanged.connect(self.recalculate_advised_routes)
        gc.addWidget(self.combo_tractors)

        gc.addWidget(QLabel("Attrezzo da usare:"))
        self.combo_tools = QComboBox()
        self.update_tools_combo()
        self.combo_tools.currentIndexChanged.connect(self.recalculate_advised_routes)
        gc.addWidget(self.combo_tools)

        gc.addWidget(QLabel("⚡ Velocità Anteprima (1x -> 50x):"))
        self.slider_speed = QSlider(Qt.Orientation.Horizontal)
        self.slider_speed.setRange(1, 50)
        self.slider_speed.setValue(30)
        self.slider_speed.valueChanged.connect(self.on_speed_changed)
        gc.addWidget(self.slider_speed)

        self.lbl_route_info = QLabel("Stato Rilievo: -")
        self.lbl_route_info.setWordWrap(True)
        self.lbl_route_info.setStyleSheet(f"color: {COLOR_ESP_CYAN}; font-weight: bold;")
        gc.addWidget(self.lbl_route_info)

        self.lbl_metrics = QLabel("Tracciato: 0 m | Salita: +0 m | Consumo: 0.0 L")
        self.lbl_metrics.setStyleSheet(f"color: {COLOR_AGRI_YELLOW}; font-weight: bold;")
        self.lbl_metrics.setWordWrap(True)
        gc.addWidget(self.lbl_metrics)

        self.btn_preview_passes = QPushButton("▶️ Simula Percorso Passate")
        self.btn_preview_passes.setStyleSheet(f"background-color: {COLOR_LEAF_GREEN}; color: white; font-weight: bold; padding: 8px; border: none;")
        self.btn_preview_passes.clicked.connect(self.start_route_preview)
        gc.addWidget(self.btn_preview_passes)

        side_layout.addWidget(grp_calc)
        side_layout.addStretch()

        left_scroll.setWidget(sidebar)
        self.main_splitter.addWidget(left_scroll)

        # COLONNA 2 (CENTRO)
        center_panel = QWidget()
        center_panel.setMinimumWidth(380)
        cl = QVBoxLayout(center_panel)
        cl.setContentsMargins(2, 6, 2, 6)

        cam_bar = QGroupBox("🎥 Controlli Vista Campo Dedicato 3D")
        cam_l = QHBoxLayout(cam_bar)
        cam_l.addWidget(QLabel("Inclinazione 3D:"))
        self.slider_tilt = QSlider(Qt.Orientation.Horizontal)
        self.slider_tilt.setRange(0, 68)
        self.slider_tilt.setValue(48)
        self.slider_tilt.valueChanged.connect(self.update_camera)
        cam_l.addWidget(self.slider_tilt)

        cam_l.addWidget(QLabel("Rotazione 3D:"))
        self.slider_yaw = QSlider(Qt.Orientation.Horizontal)
        self.slider_yaw.setRange(-180, 180)
        self.slider_yaw.setValue(-25)
        self.slider_yaw.valueChanged.connect(self.update_camera)
        cam_l.addWidget(self.slider_yaw)
        cl.addWidget(cam_bar)

        self.tabs = QTabWidget()
        self.canvas_global = MapCanvas(is_global_view=True)
        self.tabs.addTab(self.canvas_global, "🗺️ Mappa 2D Azienda")

        self.canvas_single = MapCanvas(is_global_view=False)
        self.tabs.addTab(self.canvas_single, "🚜 Passate Consigliate 3D")

        self.tab_tools = QWidget()
        self.setup_tools_dashboard()
        self.tabs.addTab(self.tab_tools, "🛠️ Dashboard Attrezzi")

        self.tab_tractors = QWidget()
        self.setup_tractors_dashboard()
        self.tabs.addTab(self.tab_tractors, "🚜 Dashboard Trattori")

        cl.addWidget(self.tabs)
        self.main_splitter.addWidget(center_panel)

        # COLONNA 3 (DESTRA)
        right_panel = QWidget()
        right_panel.setMinimumWidth(290)
        rl = QVBoxLayout(right_panel)
        rl.setContentsMargins(4, 6, 6, 6)

        grp_hist = QGroupBox("📋 Registro Storico Lavorazioni")
        gh = QVBoxLayout(grp_hist)

        h_top = QHBoxLayout()
        self.lbl_hist_title = QLabel("Campo: -")
        self.lbl_hist_title.setStyleSheet(f"color: {COLOR_AGRI_YELLOW}; font-weight: bold;")
        h_top.addWidget(self.lbl_hist_title, 1)

        btn_clear_h = QPushButton("🗑️ Azzera Storico")
        btn_clear_h.setStyleSheet("background-color: #991B1B; border: 1px solid #DC2626; color: white; padding: 5px 8px;")
        btn_clear_h.clicked.connect(self.clear_history)
        h_top.addWidget(btn_clear_h)
        gh.addLayout(h_top)

        self.lbl_hist_stats = QLabel("Interventi: 0 | Carburante Totale: 0.0 L")
        self.lbl_hist_stats.setStyleSheet(f"color: {COLOR_LEAF_GREEN}; font-weight: bold;")
        gh.addWidget(self.lbl_hist_stats)

        self.table_history = QTableWidget(0, 5)
        self.table_history.setHorizontalHeaderLabels(["Data", "Lavorazione", "Trattore", "Attrezzo", "Litri"])
        hh = self.table_history.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_history.verticalHeader().setVisible(False)
        self.table_history.setAlternatingRowColors(True)
        self.table_history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        gh.addWidget(self.table_history)

        rl.addWidget(grp_hist)
        self.main_splitter.addWidget(right_panel)

        self.main_splitter.setStretchFactor(0, 2)
        self.main_splitter.setStretchFactor(1, 5)
        self.main_splitter.setStretchFactor(2, 3)

        self.sync_overlay = SyncSpinnerOverlay(center_panel)

        self.receiver = ESP32ReceiverThread(port=APP_SYNC_PORT)
        self.receiver.packet_received.connect(self.enqueue_esp32_packet)
        self.receiver.start()

        self.on_speed_changed(self.slider_speed.value())
        self.recalculate_advised_routes()

    def showEvent(self, event):
        super().showEvent(event)
        if not hasattr(self, "_sized"):
            self._sized = True
            w = self.width()
            self.main_splitter.setSizes([int(w * 0.23), int(w * 0.47), int(w * 0.30)])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "sync_overlay"):
            self.sync_overlay.resize(self.sync_overlay.parent().size())

    def on_speed_changed(self, val):
        self.canvas_single.set_speed(val)

    def start_route_preview(self):
        self.tabs.setCurrentIndex(1)
        self.canvas_single.start_preview_animation()

    # --------------------------------------------------------------------------
    # COMUNICAZIONE WI-FI CON SCATOLA ESP32 & ASSOCIAZIONE MEZZI ALLO SCARICO
    # --------------------------------------------------------------------------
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
                self.lbl_conn_status.setText(f"📡 Ricevuto Perimetro '{fname}' -> Passate base generate.")
                self.lbl_conn_status.setStyleSheet(f"color: {COLOR_ESP_CYAN}; font-weight: bold;")

            elif ptype in ("UNOPTIMIZED_WORK", "OPTIMIZED_WORK"):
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

                # Sincronizza anche i selettori principali dell'app con il mezzo scelto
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

                f_data["obstacles"] = pkt.get("obstacles", f_data.get("obstacles", []))
                f_data["relief"] = pkt.get("relief", f_data.get("relief", 1.35))

                # Calcola consumo reale in base a distanza registrata dalla scatola + trattore/attrezzo scelti ora
                dist_m = pkt.get("distance_m", 0.0)
                if dist_m <= 0:
                    _, _, dist_m, _ = RouteAdvisorEngine.compute_advised_passes(
                        f_data["poly"], tool_w, obstacles=f_data["obstacles"], relief_scale=f_data["relief"]
                    )
                opt_factor = 0.88 if ptype == "OPTIMIZED_WORK" else 1.08
                fuel = round(((dist_m / 1000.0) / 8.0) * cons_lh * opt_factor, 1)

                tag = "Ottimizzata 3D" if ptype == "OPTIMIZED_WORK" else "Non Ottimizzata"
                f_data["history"].append({
                    "date": pkt.get("timestamp", "-"),
                    "work": f"{work_name} ({tag})",
                    "tractor": chosen_trac or "-",
                    "tool": f"{chosen_tool} ({tool_w}m)" if chosen_tool else "-",
                    "fuel": f"{fuel} L",
                })

                if ptype == "UNOPTIMIZED_WORK":
                    self.lbl_conn_status.setText(f"✅ Scaricati {len(f_data['obstacles'])} ostacoli + quote 3D su '{fname}'.")
                    self.lbl_conn_status.setStyleSheet(f"color: {COLOR_AGRI_YELLOW}; font-weight: bold;")
                else:
                    self.lbl_conn_status.setText(f"✅ Registrata lavorazione ottimizzata su '{fname}'.")
                    self.lbl_conn_status.setStyleSheet(f"color: {COLOR_LEAF_GREEN}; font-weight: bold;")

            self.combo_fields.setCurrentText(fname)
            self.save_data()
            self.recalculate_advised_routes()
            self.tabs.setCurrentIndex(1)

        self._process_next_packet()

    # --------------------------------------------------------------------------
    # CALCOLO AUTOMATICO PASSATE CONSIGLIATE
    # --------------------------------------------------------------------------
    def recalculate_advised_routes(self):
        fname = self.combo_fields.currentText()
        if not fname or fname not in self.fields_db:
            self.canvas_global.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.canvas_single.update_view(self.fields_db, None, [], [], 6.0, 0.0)
            self.table_history.setRowCount(0)
            return

        f_data = self.fields_db[fname]
        obstacles = f_data.get("obstacles", [])
        relief = f_data.get("relief", 0.0)

        tool_key = self.combo_tools.currentData()
        width = self.tools_db[tool_key]["width"] if tool_key in self.tools_db else 6.0

        advised_paths, trajectory, total_m, total_climb = RouteAdvisorEngine.compute_advised_passes(
            f_data["poly"], width, obstacles=obstacles, relief_scale=relief
        )

        trac_key = self.combo_tractors.currentData()
        cons_lh = self.tractors_db[trac_key]["consumption_lh"] if trac_key in self.tractors_db else 18.0
        slope_pen = 1.0 + (total_climb / max(total_m, 1.0)) * 2.5
        fuel = round(((total_m / 1000.0) / 8.0) * cons_lh * slope_pen, 1)

        if obstacles or relief > 0.01:
            self.lbl_route_info.setText(f"🗺️ Rilievo completo: {len(obstacles)} ostacoli aggirati + profilo 3D")
            self.lbl_route_info.setStyleSheet(f"color: {COLOR_AGRI_YELLOW}; font-weight: bold;")
        else:
            self.lbl_route_info.setText("📐 Solo perimetro mappato: passate parallele standard")
            self.lbl_route_info.setStyleSheet(f"color: {COLOR_ESP_CYAN}; font-weight: bold;")

        self.lbl_metrics.setText(f"Tracciato: {total_m:.0f} m | Salita: +{total_climb:.0f} m | Consumo Stima: {fuel} L")

        self.canvas_global.update_view(self.fields_db, fname, advised_paths, trajectory, width, 0.0)
        self.canvas_single.update_view(self.fields_db, fname, advised_paths, trajectory, width, relief)
        self.update_history_table(fname)

    def update_camera(self):
        self.canvas_single.set_camera_angles(self.slider_tilt.value(), self.slider_yaw.value())

    # --------------------------------------------------------------------------
    # STORICO & GESTIONE CAMPI / PARCO MEZZI
    # --------------------------------------------------------------------------
    def update_history_table(self, fname):
        hist = self.fields_db[fname]["history"]
        self.table_history.setRowCount(0)
        tot_l = 0.0
        for r, item in enumerate(reversed(hist)):
            self.table_history.insertRow(r)
            ftxt = item.get("fuel", "0.0 L")
            try:
                tot_l += float(ftxt.replace("L", "").strip())
            except ValueError:
                pass
            self.table_history.setItem(r, 0, QTableWidgetItem(item.get("date", "-")))
            self.table_history.setItem(r, 1, QTableWidgetItem(item.get("work", "-")))
            self.table_history.setItem(r, 2, QTableWidgetItem(item.get("tractor", "-")))
            self.table_history.setItem(r, 3, QTableWidgetItem(item.get("tool", "-")))
            fi = QTableWidgetItem(ftxt)
            fi.setForeground(QBrush(QColor(COLOR_AGRI_YELLOW)))
            self.table_history.setItem(r, 4, fi)

        self.lbl_hist_title.setText(f"Campo: {fname}")
        self.lbl_hist_stats.setText(f"Interventi: {len(hist)} | Carburante Totale: {tot_l:.1f} L")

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

    def setup_tractors_dashboard(self):
        layout = QVBoxLayout(self.tab_tractors)
        grp = QGroupBox("Aggiungi Trattore")
        fl = QHBoxLayout(grp)
        self.d_trac_name = QLineEdit()
        self.d_trac_name.setPlaceholderText("Modello Trattore")
        self.d_trac_cons = QDoubleSpinBox()
        self.d_trac_cons.setRange(1.0, 150.0)
        self.d_trac_cons.setValue(18.0)
        self.d_trac_cons.setSuffix(" L/h")
        btn = QPushButton("➕ Aggiungi")
        btn.clicked.connect(self.add_tractor)
        fl.addWidget(self.d_trac_name)
        fl.addWidget(self.d_trac_cons)
        fl.addWidget(btn)
        layout.addWidget(grp)

        self.table_tractors = QTableWidget(0, 3)
        self.table_tractors.setHorizontalHeaderLabels(["Trattore", "Consumo", "Azioni"])
        self.table_tractors.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table_tractors)
        self.refresh_tractors_table()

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
            b = QPushButton("🗑️ Elimina")
            b.setStyleSheet("background-color: #991B1B; color: white;")
            b.clicked.connect(lambda _, name=k: self.del_tractor(name))
            self.table_tractors.setCellWidget(r, 2, b)

    def del_tractor(self, name):
        if QMessageBox.question(self, "Conferma", f"Eliminare '{name}'?") == QMessageBox.StandardButton.Yes:
            del self.tractors_db[name]
            self.update_tractors_combo()
            self.refresh_tractors_table()
            self.save_data()

    def setup_tools_dashboard(self):
        layout = QVBoxLayout(self.tab_tools)
        grp = QGroupBox("Aggiungi Attrezzo")
        fl = QHBoxLayout(grp)
        self.d_tool_name = QLineEdit()
        self.d_tool_name.setPlaceholderText("Nome Attrezzo")
        self.d_tool_w = QDoubleSpinBox()
        self.d_tool_w.setRange(0.5, 50.0)
        self.d_tool_w.setValue(6.0)
        self.d_tool_w.setSuffix(" m")
        btn = QPushButton("➕ Aggiungi")
        btn.clicked.connect(self.add_tool)
        fl.addWidget(self.d_tool_name)
        fl.addWidget(self.d_tool_w)
        fl.addWidget(btn)
        layout.addWidget(grp)

        self.table_tools = QTableWidget(0, 3)
        self.table_tools.setHorizontalHeaderLabels(["Attrezzo", "Larghezza", "Azioni"])
        self.table_tools.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table_tools)
        self.refresh_tools_table()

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
            b = QPushButton("🗑️ Elimina")
            b.setStyleSheet("background-color: #991B1B; color: white;")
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
        QMainWindow, QWidget {{ background-color: {COLOR_BG_DARK}; color: #F3F4F6; font-family: Segoe UI, sans-serif; font-size: 13px; }}
        QGroupBox {{ background-color: {COLOR_PANEL_DARK}; border: 1px solid {COLOR_FOREST_DARK}; border-radius: 8px; margin-top: 8px; padding-top: 8px; font-weight: bold; color: {COLOR_LEAF_GREEN}; }}
        QLineEdit, QComboBox, QDoubleSpinBox {{ background-color: {COLOR_INPUT_DARK}; border: 1px solid {COLOR_FOREST_DARK}; border-radius: 5px; padding: 4px 6px; color: white; }}
        QPushButton {{ background-color: {COLOR_FOREST_DARK}; border: 1px solid {COLOR_LEAF_GREEN}; border-radius: 6px; padding: 5px 8px; color: white; font-weight: 600; }}
        QSlider::groove:horizontal {{ height: 6px; background: {COLOR_INPUT_DARK}; border-radius: 3px; }}
        QSlider::handle:horizontal {{ background: {COLOR_AGRI_YELLOW}; width: 16px; margin: -5px 0; border-radius: 8px; }}
        QTableWidget {{ background-color: {COLOR_INPUT_DARK}; alternate-background-color: #151E18; border: 1px solid {COLOR_FOREST_DARK}; }}
        QHeaderView::section {{ background-color: {COLOR_PANEL_DARK}; color: {COLOR_AGRI_YELLOW}; padding: 5px; font-weight: bold; }}
        QTabBar::tab {{ background-color: {COLOR_PANEL_DARK}; color: #9CA3AF; padding: 8px 12px; }}
        QTabBar::tab:selected {{ background-color: {COLOR_LEAF_GREEN}; color: white; font-weight: bold; }}
    """)
    w = MainAppWindow()
    w.showMaximized()
    sys.exit(app.exec())