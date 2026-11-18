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

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPolygonF
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QLineEdit, QSlider, QPushButton, QGroupBox,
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
    def generate_hidden_obstacles(poly):
        minx, miny, maxx, maxy = poly.bounds
        obs_types = [("Albero", 5.0), ("Traliccio", 3.5), ("Masso/Pozzo", 4.2)]
        obs_list = []
        n_obs = np.random.randint(2, 5)
        for idx in range(n_obs):
            for _ in range(45):
                rx = np.random.uniform(minx + 16, maxx - 16)
                ry = np.random.uniform(miny + 16, maxy - 16)
                if poly.buffer(-11).contains(Point(rx, ry)):
                    otype, rad = obs_types[idx % len(obs_types)]
                    obs_list.append({"x": float(rx), "y": float(ry), "radius": rad, "type": otype})
                    break
        return obs_list

    @staticmethod
    def build_perimeter_trajectory(poly, width=6.0):
        inset = poly.buffer(-(width / 2.0))
        if inset.is_empty or not isinstance(inset, Polygon):
            inset = poly
        coords = list(inset.exterior.coords)
        traj = []
        for k in range(len(coords) - 1):
            p1, p2 = np.array(coords[k]), np.array(coords[k + 1])
            steps = max(int(np.linalg.norm(p2 - p1) / 0.8), 6)
            for t in np.linspace(0, 1, steps, endpoint=False):
                pt = (1 - t) * p1 + t * p2
                traj.append((float(pt[0]), float(pt[1])))
        if coords:
            traj.append((float(coords[-1][0]), float(coords[-1][1])))
        return traj

    @staticmethod
    def build_work_trajectory(poly, width=6.0, obstacles=None):
        centroid = poly.centroid
        min_rect = poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        edge_vectors = [np.array(rect_coords[i + 1]) - np.array(rect_coords[i]) for i in range(4)]
        longest_vec = edge_vectors[np.argmax([np.linalg.norm(v) for v in edge_vectors])]
        angle_rad = np.arctan2(longest_vec[1], longest_vec[0])

        rot_poly = rotate(poly, -angle_rad, use_radians=True, origin=centroid)
        minx, miny, maxx, maxy = rot_poly.bounds
        y_coords = np.arange(miny + width / 2.0, maxy, width)

        swaths_rot = []
        for y in y_coords:
            inter = rot_poly.intersection(LineString([(minx - 300, y), (maxx + 300, y)]))
            if isinstance(inter, LineString) and not inter.is_empty:
                swaths_rot.append(inter)
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    if not g.is_empty:
                        swaths_rot.append(g)

        swaths = [rotate(s, angle_rad, use_radians=True, origin=centroid) for s in swaths_rot]
        ordered = []
        for i, line in enumerate(swaths[0::2] + swaths[1::2]):
            c = list(line.coords)
            ordered.append(c[::-1] if i % 2 == 1 else c)

        traj = []
        for swath in ordered:
            for k in range(len(swath) - 1):
                p1, p2 = np.array(swath[k]), np.array(swath[k + 1])
                steps = max(int(np.linalg.norm(p2 - p1) / 0.8), 4)
                for t in np.linspace(0, 1, steps, endpoint=False):
                    pt = (1 - t) * p1 + t * p2
                    adj = np.array([pt[0], pt[1]], dtype=float)
                    if obstacles:
                        for obs in obstacles:
                            oc = np.array([obs["x"], obs["y"]])
                            safe_d = obs["radius"] + (width / 2.0) + 1.5
                            vec = adj - oc
                            d = np.linalg.norm(vec)
                            if d < safe_d:
                                push = vec / d if d > 1e-4 else np.array([1.0, 0.0])
                                adj = oc + push * safe_d
                    traj.append((float(adj[0]), float(adj[1])))
        return traj


class TractorFieldCanvas(QWidget):
    simulation_done = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.poly = None
        self.trajectory = []
        self.trail = []
        self.obstacles = []
        self.step = 0
        self.mode_color = QColor("#06B6D4")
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

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor("#0E1410"))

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

        pts = [to_scr(x, y) for x, y in self.poly.exterior.coords]
        p.setBrush(QBrush(QColor(56, 78, 62, 160)))
        p.setPen(QPen(QColor("#68A338"), 2))
        p.drawPolygon(QPolygonF(pts))

        for obs in self.obstacles:
            oc = to_scr(obs["x"], obs["y"])
            r_px = max(6, int(obs["radius"] * scale))
            p.setBrush(QBrush(QColor(220, 38, 38, 120)))
            p.setPen(QPen(QColor("#EF4444"), 1.5))
            p.drawEllipse(oc, r_px, r_px)

        if len(self.trail) > 1:
            p.setPen(QPen(self.mode_color, 3))
            scr_trail = [to_scr(x, y) for x, y in self.trail]
            for i in range(len(scr_trail) - 1):
                p.drawLine(scr_trail[i], scr_trail[i + 1])

            cur = scr_trail[-1]
            p.setBrush(QBrush(QColor("#DC2626")))
            p.setPen(QPen(QColor("#FFFFFF"), 1.5))
            p.drawEllipse(cur, 8, 8)
            p.setBrush(QBrush(QColor("#F97316")))
            p.drawRect(int(cur.x() - 4), int(cur.y() - 4), 8, 8)


class ESP32BoxWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("📡 SCATOLA MAGNETICA ESP32 (Unità sul Trattore)")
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

        grp_cfg = QGroupBox("1. Campo & Configurazione Trattore")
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
        self.btn_delete_field.setStyleSheet("background-color: #991B1B; border: 1px solid #DC2626; color: white;")
        self.btn_delete_field.clicked.connect(self.delete_selected_field)
        field_row.addWidget(self.btn_delete_field)
        gl.addLayout(field_row)

        self.btn_random_field = QPushButton("🎲 Genera Nuovo Campo Casuale")
        self.btn_random_field.setStyleSheet("background-color: #2563EB; color: white; font-weight: bold; padding: 6px 10px;")
        self.btn_random_field.clicked.connect(self.generate_random_field)
        gl.addWidget(self.btn_random_field)

        gl.addWidget(QLabel("Trattore:"))
        self.combo_tractor = QComboBox()
        self.combo_tractor.addItems(["John Deere 6155R", "New Holland T7", "Fendt 724 Vario"])
        gl.addWidget(self.combo_tractor)

        gl.addWidget(QLabel("Attrezzo:"))
        self.combo_tool = QComboBox()
        self.combo_tool.addItem("Barra Diserbo Gaspardo (6.0m)", ("Barra Diserbo Gaspardo", 6.0))
        self.combo_tool.addItem("Seminatrice Maschio (4.5m)", ("Seminatrice Maschio", 4.5))
        self.combo_tool.addItem("Aratro 3 Vomeri (3.0m)", ("Aratro 3 Vomeri", 3.0))
        gl.addWidget(self.combo_tool)

        gl.addWidget(QLabel("Nome Lavorazione:"))
        self.txt_work = QLineEdit("Diserbo Primaverile")
        gl.addWidget(self.txt_work)

        gl.addWidget(QLabel("⚡ Velocità Simulazione (1x -> 50x):"))
        self.slider_spd = QSlider(Qt.Orientation.Horizontal)
        self.slider_spd.setRange(1, 50)
        self.slider_spd.setValue(30)
        self.slider_spd.valueChanged.connect(self.on_speed_changed)
        gl.addWidget(self.slider_spd)

        left.addWidget(grp_cfg)

        grp_ops = QGroupBox("2. Azioni Scatola ESP32 in Campo")
        go = QVBoxLayout(grp_ops)

        self.btn_perim = QPushButton("1️⃣ Registra Perimetro Campo Nuovo")
        self.btn_perim.setStyleSheet("background-color: #06B6D4; color: #0E1410; font-weight: bold; padding: 8px;")
        self.btn_perim.clicked.connect(self.run_perimeter)
        go.addWidget(self.btn_perim)

        self.btn_unopt = QPushButton("2️⃣ Lavorazione NON Ottimizzata (+ Rilievo Ostacoli/3D)")
        self.btn_unopt.setStyleSheet("background-color: #68A338; color: white; font-weight: bold; padding: 8px;")
        self.btn_unopt.clicked.connect(self.run_unoptimized)
        go.addWidget(self.btn_unopt)

        self.btn_opt = QPushButton("3️⃣ Lavorazione OTTIMIZZATA (Su Passate App)")
        self.btn_opt.setStyleSheet("background-color: #FFDE00; color: #0E1410; font-weight: bold; padding: 8px;")
        self.btn_opt.clicked.connect(self.run_optimized)
        go.addWidget(self.btn_opt)

        left.addWidget(grp_ops)

        grp_mem = QGroupBox("3. Memoria Flash ESP32 & Wi-Fi Casa")
        gm = QVBoxLayout(grp_mem)

        self.list_flash = QListWidget()
        gm.addWidget(self.list_flash)

        self.btn_send_home = QPushButton("🏠 Rientra in Azienda (Invia Dati all'App)")
        self.btn_send_home.setStyleSheet("background-color: #F97316; color: white; font-weight: bold; padding: 9px;")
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

            # Aggiorna anche eventuali pacchetti in attesa nella memoria flash della ESP32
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
        _, width = self.combo_tool.currentData()
        traj = FieldPhysics.build_perimeter_trajectory(finfo["poly"], width)

        self.current_sim_payload = {
            "packet_type": "PERIMETER",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, [], "#06B6D4")

    def run_unoptimized(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        tool_name, width = self.combo_tool.currentData()
        obs = finfo["obstacles"]
        traj = FieldPhysics.build_work_trajectory(finfo["poly"], width, obstacles=obs)

        self.current_sim_payload = {
            "packet_type": "UNOPTIMIZED_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": finfo["relief"],
            "work_name": self.txt_work.text().strip() or "Lavorazione Base",
            "tractor": self.combo_tractor.currentText(),
            "tool": f"{tool_name} ({width}m)",
            "fuel": round(np.random.uniform(8.2, 11.4), 1),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#68A338")

    def run_optimized(self):
        fname = self.combo_field.currentText()
        if not fname or fname not in self.virtual_fields:
            QMessageBox.warning(self, "Nessun Campo", "Seleziona o genera prima un campo.")
            return

        finfo = self.virtual_fields[fname]
        tool_name, width = self.combo_tool.currentData()
        obs = finfo["obstacles"]
        traj = FieldPhysics.build_work_trajectory(finfo["poly"], width, obstacles=obs)

        self.current_sim_payload = {
            "packet_type": "OPTIMIZED_WORK",
            "field_name": fname,
            "coords_utm": list(finfo["poly"].exterior.coords),
            "obstacles": obs,
            "relief": finfo["relief"],
            "work_name": self.txt_work.text().strip() or "Lavorazione Ottimizzata",
            "tractor": self.combo_tractor.currentText(),
            "tool": f"{tool_name} ({width}m)",
            "fuel": round(np.random.uniform(6.4, 8.9), 1),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.canvas.start_run(finfo["poly"], traj, obs, "#FFDE00")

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
            f"📡 {sent_count} pacchetti inviati via Wi-Fi all'App Aziendale!\nMemoria ESP32 svuotata.",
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
                self.list_flash.addItem(f"🗺️ [PERIMETRO] {fname}")
            elif ptype == "UNOPTIMIZED_WORK":
                self.list_flash.addItem(f"🚜 [NON OTTIMIZZATO] {fname} (+{len(pkt['obstacles'])} ostacoli + 3D)")
            else:
                self.list_flash.addItem(f"🏆 [OTTIMIZZATO] {fname} ({pkt['work_name']})")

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
        QMainWindow, QWidget { background-color: #121A14; color: #F3F4F6; font-family: Segoe UI, sans-serif; }
        QGroupBox { background-color: #1B261E; border: 1px solid #384E3E; border-radius: 8px; margin-top: 8px; padding-top: 10px; font-weight: bold; color: #68A338; }
        QLineEdit, QComboBox, QListWidget { background-color: #0E1410; border: 1px solid #384E3E; border-radius: 5px; padding: 5px; color: white; }
        QPushButton { background-color: #384E3E; border-radius: 6px; padding: 6px; color: white; }
        QSlider::groove:horizontal { height: 6px; background: #0E1410; border-radius: 3px; }
        QSlider::handle:horizontal { background: #FFDE00; width: 16px; margin: -5px 0; border-radius: 8px; }
    """)
    w = ESP32BoxWindow()
    w.show()
    sys.exit(app.exec())