import sys
import json
import socket
import datetime
import os
import numpy as np
from pyproj import Transformer
from shapely.geometry import Polygon, LineString, MultiLineString
from shapely.affinity import rotate

from PyQt6.QtCore import Qt, QTimer, QPointF, QThread, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QPolygonF
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QDoubleSpinBox, QLineEdit, QSlider, QPushButton, QGroupBox,
    QTabWidget, QInputDialog, QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox,
    QAbstractItemView
)

transformer = Transformer.from_crs("EPSG:4326", "EPSG:32632", always_xy=True)
SAVE_FILE = "azienda_agricola.json"

# ------------------------------------------------------------------------------
# 1. THREAD SERVER UDP (Ricezione dati GPS dall'esterno)
# ------------------------------------------------------------------------------
class UDPListenerThread(QThread):
    new_packet_signal = pyqtSignal(dict)

    def __init__(self, port=5005):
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
                data, _ = sock.recvfrom(2048)
                pkt = json.loads(data.decode('utf-8'))
                self.new_packet_signal.emit(pkt)
            except socket.timeout:
                pass
            except Exception:
                pass
        sock.close()

    def stop(self):
        self.running = False
        self.wait()

# ------------------------------------------------------------------------------
# 2. MOTORE GEOMETRICO
# ------------------------------------------------------------------------------
class AgricultureEngine:
    @staticmethod
    def calculate_optimal_route(field_poly, working_width):
        centroid = field_poly.centroid
        min_rect = field_poly.minimum_rotated_rectangle
        rect_coords = list(min_rect.exterior.coords)
        
        edge_vectors = [np.array(rect_coords[i+1]) - np.array(rect_coords[i]) for i in range(4)]
        lengths = [np.linalg.norm(v) for v in edge_vectors]
        longest_vec = edge_vectors[np.argmax(lengths)]
        angle_rad = np.arctan2(longest_vec[1], longest_vec[0])
        
        rotated_poly = rotate(field_poly, -angle_rad, use_radians=True, origin=centroid)
        minx, miny, maxx, maxy = rotated_poly.bounds
        
        y_coords = np.arange(miny + working_width / 2.0, maxy, working_width)
        swaths_rotated = []
        
        for y in y_coords:
            scan_line = LineString([(minx - 300, y), (maxx + 300, y)])
            inter = rotated_poly.intersection(scan_line)
            if isinstance(inter, LineString) and not inter.is_empty:
                swaths_rotated.append(inter)
            elif isinstance(inter, MultiLineString):
                for g in inter.geoms:
                    swaths_rotated.append(g)

        swaths = [rotate(s, angle_rad, use_radians=True, origin=centroid) for s in swaths_rotated]
        
        even_swaths = swaths[0::2]
        odd_swaths = swaths[1::2]
        ordered_swaths = []
        
        for i, line in enumerate(even_swaths + odd_swaths):
            coords = list(line.coords)
            if i % 2 == 1:
                coords = coords[::-1]
            ordered_swaths.append(coords)
            
        trajectory = []
        for swath in ordered_swaths:
            for k in range(len(swath) - 1):
                p1, p2 = np.array(swath[k]), np.array(swath[k+1])
                dist = np.linalg.norm(p2 - p1)
                steps = max(int(dist / 0.5), 5)
                for t in np.linspace(0, 1, steps, endpoint=False):
                    trajectory.append((1 - t) * p1 + t * p2)
            trajectory.append(np.array(swath[-1]))

        return swaths, trajectory

# ------------------------------------------------------------------------------
# 3. MAP CANVAS CON SIMULAZIONE AD ALTA VELOCITÀ
# ------------------------------------------------------------------------------
class MapCanvas(QWidget):
    def __init__(self, is_global_view=False, parent=None):
        super().__init__(parent)
        self.is_global_view = is_global_view
        self.all_fields = {}
        self.active_field_name = None
        self.swaths = []
        self.trajectory = []
        self.working_width = 6.0
        
        self.current_step = 0
        self.covered_polygons = []
        self.incoming_pts = []
        
        self.step_increment = 1  # Numero di punti percorsi ad ogni tick
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.advance_tractor)
        self.speed_ms = 15

    def set_speed(self, speed_val):
        """Mappa il valore dello slider sia sul timer sia sui salti di passo (step_increment)."""
        # speed_val va da 1 (lentissimo) a 50 (ultra veloce)
        if speed_val <= 10:
            self.speed_ms = 40 - (speed_val * 3) # da 37ms a 10ms
            self.step_increment = 1
        elif speed_val <= 30:
            self.speed_ms = 10
            self.step_increment = speed_val - 9  # da 2 a 21 punti per frame
        else:
            self.speed_ms = 1 # Timer a 1ms
            self.step_increment = (speed_val - 29) * 3 # fino a 63 punti per frame

        if self.timer.isActive():
            self.timer.setInterval(self.speed_ms)

    def update_data(self, all_fields, active_name=None, swaths=[], trajectory=[], width=6.0):
        self.all_fields = all_fields
        self.active_field_name = active_name
        self.swaths = swaths
        self.trajectory = trajectory
        self.working_width = width
        self.current_step = 0
        self.covered_polygons = []
        self.timer.stop()
        self.update()

    def start_simulation(self):
        if self.trajectory:
            self.current_step = 0
            self.covered_polygons = []
            self.timer.start(self.speed_ms)

    def advance_tractor(self):
        if self.current_step < len(self.trajectory) - 1:
            # Avanza di 'step_increment' punti alla volta per velocizzare
            next_step = min(self.current_step + self.step_increment, len(self.trajectory) - 1)
            
            for s in range(self.current_step, next_step):
                p1 = np.array(self.trajectory[s])
                p2 = np.array(self.trajectory[s + 1])
                
                direction = p2 - p1
                dist = np.linalg.norm(direction)
                if dist > 0:
                    norm_dir = direction / dist
                    perp_dir = np.array([-norm_dir[1], norm_dir[0]])
                    half_w = self.working_width / 2.0
                    
                    left1 = p1 + perp_dir * half_w
                    right1 = p1 - perp_dir * half_w
                    left2 = p2 + perp_dir * half_w
                    right2 = p2 - perp_dir * half_w
                    
                    self.covered_polygons.append(([left1, right1, right2, left2], p2, direction))
                    
            self.current_step = next_step
            self.update()
        else:
            self.timer.stop()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#111827"))

        if not self.all_fields:
            return

        if self.is_global_view:
            target_polys = [f_data["poly"] for f_data in self.all_fields.values()]
        else:
            if self.active_field_name in self.all_fields:
                target_polys = [self.all_fields[self.active_field_name]["poly"]]
            else:
                return

        all_x, all_y = [], []
        for poly in target_polys:
            minx, miny, maxx, maxy = poly.bounds
            all_x.extend([minx, maxx])
            all_y.extend([miny, maxy])
            
        minx, maxx = min(all_x), max(all_x)
        miny, maxy = min(all_y), max(all_y)
        w_meter = max(maxx - minx, 1)
        h_meter = max(maxy - miny, 1)
        
        margin = 60
        scale_x = (self.width() - 2 * margin) / w_meter
        scale_y = (self.height() - 2 * margin) / h_meter
        scale = min(scale_x, scale_y)
        
        def to_screen(x, y):
            sx = margin + (x - minx) * scale
            sy = self.height() - (margin + (y - miny) * scale)
            return QPointF(sx, sy)

        # 1. Poligoni
        for name, f_data in self.all_fields.items():
            if not self.is_global_view and name != self.active_field_name:
                continue
                
            poly = f_data["poly"]
            color = f_data.get("color", QColor("#3b82f6"))
            pts = [to_screen(x, y) for x, y in poly.exterior.coords]
            qpoly = QPolygonF(pts)
            
            painter.setBrush(QBrush(color.lighter(140) if name == self.active_field_name else color))
            painter.setPen(QPen(QColor("#ffffff"), 2.5 if name == self.active_field_name else 1.2))
            painter.drawPolygon(qpoly)

            cx, cy = poly.centroid.x, poly.centroid.y
            pt_center = to_screen(cx, cy)
            painter.setPen(QPen(QColor("#ffffff")))
            painter.drawText(int(pt_center.x() - 40), int(pt_center.y()), name)

        # 2. Linee Guida
        if not self.is_global_view:
            painter.setPen(QPen(QColor(255, 255, 255, 70), 1, Qt.PenStyle.DotLine))
            for swath in self.swaths:
                pts = [to_screen(x, y) for x, y in swath.coords]
                for i in range(len(pts) - 1):
                    painter.drawLine(pts[i], pts[i+1])

        # 3. Evidenziatore Lavoro
        highlight_color = QColor(34, 197, 94, 130)
        painter.setBrush(QBrush(highlight_color))
        painter.setPen(Qt.PenStyle.NoPen)
        for poly_band, _, _ in self.covered_polygons:
            band_pts = [to_screen(pt[0], pt[1]) for pt in poly_band]
            painter.drawPolygon(QPolygonF(band_pts))

        # 4. Trattore
        if not self.is_global_view and self.covered_polygons:
            _, last_pos, direction = self.covered_polygons[-1]
            pos_scr = to_screen(last_pos[0], last_pos[1])
            angle = np.arctan2(-direction[1], direction[0])
            
            painter.save()
            painter.translate(pos_scr)
            painter.rotate(np.degrees(angle))
            painter.setBrush(QBrush(QColor("#ef4444")))
            painter.setPen(QPen(QColor("#ffffff"), 1.5))
            painter.drawPolygon(QPolygonF([QPointF(10, 0), QPointF(-7, -6), QPointF(-3, 0), QPointF(-7, 6)]))
            painter.restore()

        # 5. Punti GPS Streaming
        if self.incoming_pts:
            pts_scr = [to_screen(x, y) for x, y in self.incoming_pts]
            painter.setPen(QPen(QColor("#f59e0b"), 3))
            for i in range(len(pts_scr)-1):
                painter.drawLine(pts_scr[i], pts_scr[i+1])

# ------------------------------------------------------------------------------
# 4. INTERFACCIA UTENTE PRINCIPALE
# ------------------------------------------------------------------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AgriPath Enterprise - Gestione Aziendale & Guida Satellitare")
        self.resize(1420, 920)

        self.fields_db, self.tools_db, self.tractors_db = self.load_fields_from_file()

        main_widget = QWidget()
        main_layout = QHBoxLayout(main_widget)
        self.setCentralWidget(main_widget)

        # --- SIDEBAR CONTROLLI ---
        sidebar = QWidget()
        sidebar.setFixedWidth(410)
        side_layout = QVBoxLayout(sidebar)

        # 1. Gestione Campo
        group_manage = QGroupBox("1. Gestione Campo Selezionato")
        gm_layout = QVBoxLayout(group_manage)
        
        self.combo_fields = QComboBox()
        self.combo_fields.addItems(list(self.fields_db.keys()))
        self.combo_fields.currentIndexChanged.connect(self.on_field_changed)
        gm_layout.addWidget(self.combo_fields)

        btn_box = QHBoxLayout()
        self.btn_rename = QPushButton("✏️ Rinomina Campo")
        self.btn_rename.clicked.connect(self.rename_current_field)
        btn_box.addWidget(self.btn_rename)

        self.btn_delete = QPushButton("🗑️ Elimina Campo")
        self.btn_delete.setStyleSheet("background-color: #dc2626; color: white;")
        self.btn_delete.clicked.connect(self.delete_current_field)
        btn_box.addWidget(self.btn_delete)
        gm_layout.addLayout(btn_box)

        side_layout.addWidget(group_manage)
        side_layout.addSpacing(10)

        # 2. Configurazione Lavorazione & Mezzi
        group_machinery = QGroupBox("2. Configurazione Lavorazione & Mezzi")
        gmac_layout = QVBoxLayout(group_machinery)
        
        gmac_layout.addWidget(QLabel("Nome/Tipo Lavorazione:"))
        self.input_work_name = QLineEdit()
        self.input_work_name.setPlaceholderText("Es. Diserbo Pre-Emergenza, Aratura...")
        self.input_work_name.setText("Lavorazione Standard")
        gmac_layout.addWidget(self.input_work_name)

        gmac_layout.addWidget(QLabel("Seleziona Trattore:"))
        self.combo_tractors = QComboBox()
        self.update_tractors_combo()
        self.combo_tractors.currentIndexChanged.connect(self.recalculate)
        gmac_layout.addWidget(self.combo_tractors)

        gmac_layout.addWidget(QLabel("Seleziona Attrezzo:"))
        self.combo_tools = QComboBox()
        self.update_tools_combo()
        self.combo_tools.currentIndexChanged.connect(self.on_tool_selected)
        gmac_layout.addWidget(self.combo_tools)

        self.lbl_selected_width = QLabel("Larghezza Lavoro Attrezzo: 6.0 m")
        self.lbl_selected_width.setStyleSheet("font-weight: bold; color: #3b82f6;")
        gmac_layout.addWidget(self.lbl_selected_width)

        # SLIDER VELOCITÀ POTENZIATO
        gmac_layout.addWidget(QLabel("⚡ Velocità Simulazione (1x -> 50x):"))
        self.slider_speed = QSlider(Qt.Orientation.Horizontal)
        self.slider_speed.setRange(1, 50)
        self.slider_speed.setValue(20)
        self.slider_speed.valueChanged.connect(self.on_speed_changed)
        gmac_layout.addWidget(self.slider_speed)

        self.lbl_calculated_info = QLabel("Lunghezza Tracciato: 0 m | Consumo: 0.0 L")
        self.lbl_calculated_info.setStyleSheet("color: #10b981; font-weight: bold;")
        gmac_layout.addWidget(self.lbl_calculated_info)

        self.btn_start = QPushButton("▶ Avvia Lavorazione Velocizzata")
        self.btn_start.setStyleSheet("background-color: #16a34a; color: white; font-weight: bold; padding: 10px;")
        self.btn_start.clicked.connect(self.start_work_session)
        gmac_layout.addWidget(self.btn_start)
        side_layout.addWidget(group_machinery)

        side_layout.addSpacing(10)

        self.btn_save = QPushButton("💾 Salva Stato Azienda Agricola")
        self.btn_save.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 8px;")
        self.btn_save.clicked.connect(self.save_fields_to_file)
        side_layout.addWidget(self.btn_save)

        side_layout.addSpacing(10)

        # Tabella Registro Lavorazioni
        group_history = QGroupBox("3. Registro Storico Lavorazioni (Sola Lettura)")
        gh_layout = QVBoxLayout(group_history)
        self.table_history = QTableWidget(0, 5)
        self.table_history.setHorizontalHeaderLabels(["Data", "Lavorazione", "Trattore", "Attrezzo", "Litri Consumati"])
        self.table_history.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table_history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_history.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        gh_layout.addWidget(self.table_history)
        side_layout.addWidget(group_history)

        main_layout.addWidget(sidebar)

        # --- AREA TAB WIDGET ---
        self.tabs = QTabWidget()
        
        self.canvas_global = MapCanvas(is_global_view=True)
        self.tabs.addTab(self.canvas_global, "🗺️ Mappa Completa Azienda")
        
        self.canvas_single = MapCanvas(is_global_view=False)
        self.tabs.addTab(self.canvas_single, "🚜 Schermata Campo Dedicato")

        self.tab_tools_dashboard = QWidget()
        self.setup_tools_dashboard()
        self.tabs.addTab(self.tab_tools_dashboard, "🛠️ Dashboard Attrezzi")

        self.tab_tractors_dashboard = QWidget()
        self.setup_tractors_dashboard()
        self.tabs.addTab(self.tab_tractors_dashboard, "🚜 Dashboard Trattori")

        main_layout.addWidget(self.tabs)

        self.udp_thread = UDPListenerThread(port=5005)
        self.udp_thread.new_packet_signal.connect(self.handle_udp_packet)
        self.udp_thread.start()

        self.incoming_gps_pts = []
        self.on_tool_selected()
        self.on_speed_changed(self.slider_speed.value())
        self.recalculate()

    # --------------------------------------------------------------------------
    # DASHBOARD TRATTORI (TAB 4)
    # --------------------------------------------------------------------------
    def setup_tractors_dashboard(self):
        layout = QVBoxLayout(self.tab_tractors_dashboard)
        
        group_add = QGroupBox("Aggiungi Nuovo Trattore al Parco Macchine")
        form_layout = QHBoxLayout(group_add)
        
        self.dash_trac_name = QLineEdit()
        self.dash_trac_name.setPlaceholderText("Nome/Modello (es. John Deere 6155R)")
        
        self.dash_trac_cons = QDoubleSpinBox()
        self.dash_trac_cons.setRange(1.0, 150.0)
        self.dash_trac_cons.setValue(18.0)
        self.dash_trac_cons.setSuffix(" L/h")
        
        btn_add_trac = QPushButton("➕ Aggiungi Trattore")
        btn_add_trac.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 6px 12px;")
        btn_add_trac.clicked.connect(self.add_tractor_from_dashboard)
        
        form_layout.addWidget(QLabel("Trattore:"))
        form_layout.addWidget(self.dash_trac_name)
        form_layout.addWidget(QLabel("Consumo Medio Orario:"))
        form_layout.addWidget(self.dash_trac_cons)
        form_layout.addWidget(btn_add_trac)
        
        layout.addWidget(group_add)

        group_list = QGroupBox("Parco Trattori Registrati")
        list_layout = QVBoxLayout(group_list)
        
        self.table_tractors = QTableWidget(0, 2)
        self.table_tractors.setHorizontalHeaderLabels(["Nome / Modello Trattore", "Consumo Medio (L/h)"])
        self.table_tractors.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table_tractors.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        list_layout.addWidget(self.table_tractors)
        
        btn_del_trac = QPushButton("🗑️ Rimuovi Trattore Selezionato")
        btn_del_trac.setStyleSheet("background-color: #dc2626; color: white;")
        btn_del_trac.clicked.connect(self.delete_tractor_from_dashboard)
        list_layout.addWidget(btn_del_trac)
        
        layout.addWidget(group_list)
        self.refresh_tractors_table()

    def add_tractor_from_dashboard(self):
        name = self.dash_trac_name.text().strip()
        cons = self.dash_trac_cons.value()
        
        if not name:
            QMessageBox.warning(self, "Attenzione", "Inserisci il nome del trattore.")
            return
            
        self.tractors_db[name] = {"consumption_lh": cons}
        self.dash_trac_name.clear()
        
        self.update_tractors_combo()
        self.refresh_tractors_table()
        self.save_fields_to_file()
        self.recalculate()

    def delete_tractor_from_dashboard(self):
        selected_row = self.table_tractors.currentRow()
        if selected_row < 0: return
        item = self.table_tractors.item(selected_row, 0)
        if item:
            trac_name = item.text()
            del self.tractors_db[trac_name]
            self.update_tractors_combo()
            self.refresh_tractors_table()
            self.save_fields_to_file()
            self.recalculate()

    def update_tractors_combo(self):
        self.combo_tractors.blockSignals(True)
        self.combo_tractors.clear()
        for t_name, t_info in self.tractors_db.items():
            self.combo_tractors.addItem(f"{t_name} ({t_info['consumption_lh']} L/h)", t_name)
        self.combo_tractors.blockSignals(False)

    def refresh_tractors_table(self):
        self.table_tractors.setRowCount(0)
        for row_idx, (t_name, t_info) in enumerate(self.tractors_db.items()):
            self.table_tractors.insertRow(row_idx)
            self.table_tractors.setItem(row_idx, 0, QTableWidgetItem(t_name))
            self.table_tractors.setItem(row_idx, 1, QTableWidgetItem(f"{t_info['consumption_lh']} L/h"))

    # --------------------------------------------------------------------------
    # DASHBOARD ATTREZZI (TAB 3)
    # --------------------------------------------------------------------------
    def setup_tools_dashboard(self):
        layout = QVBoxLayout(self.tab_tools_dashboard)
        
        group_add = QGroupBox("Aggiungi Nuovo Attrezzo al Parco Macchine")
        form_layout = QHBoxLayout(group_add)
        
        self.dash_input_name = QLineEdit()
        self.dash_input_name.setPlaceholderText("Nome (es. Barra Gaspardo)")
        
        self.dash_input_type = QLineEdit()
        self.dash_input_type.setPlaceholderText("Tipo (es. Diserbo, Semina)")
        
        self.dash_spin_width = QDoubleSpinBox()
        self.dash_spin_width.setRange(0.5, 50.0)
        self.dash_spin_width.setValue(6.0)
        self.dash_spin_width.setSuffix(" m")
        
        btn_add_tool = QPushButton("➕ Aggiungi Attrezzo")
        btn_add_tool.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 6px 12px;")
        btn_add_tool.clicked.connect(self.add_tool_from_dashboard)
        
        form_layout.addWidget(QLabel("Nome:"))
        form_layout.addWidget(self.dash_input_name)
        form_layout.addWidget(QLabel("Tipo:"))
        form_layout.addWidget(self.dash_input_type)
        form_layout.addWidget(QLabel("Larghezza:"))
        form_layout.addWidget(self.dash_spin_width)
        form_layout.addWidget(btn_add_tool)
        
        layout.addWidget(group_add)

        group_list = QGroupBox("Parco Attrezzi Registrati")
        list_layout = QVBoxLayout(group_list)
        
        self.table_tools = QTableWidget(0, 3)
        self.table_tools.setHorizontalHeaderLabels(["Nome Attrezzo", "Tipo / Modello", "Larghezza (m)"])
        self.table_tools.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table_tools.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        list_layout.addWidget(self.table_tools)
        
        btn_del_tool = QPushButton("🗑️ Rimuovi Attrezzo Selezionato")
        btn_del_tool.setStyleSheet("background-color: #dc2626; color: white;")
        btn_del_tool.clicked.connect(self.delete_tool_from_dashboard)
        list_layout.addWidget(btn_del_tool)
        
        layout.addWidget(group_list)
        self.refresh_tools_table()

    def add_tool_from_dashboard(self):
        name = self.dash_input_name.text().strip()
        t_type = self.dash_input_type.text().strip() or "Generico"
        width = self.dash_spin_width.value()
        
        if not name:
            QMessageBox.warning(self, "Attenzione", "Inserisci il nome dell'attrezzo.")
            return
            
        self.tools_db[name] = {"type": t_type, "width": width}
        self.dash_input_name.clear()
        self.dash_input_type.clear()
        
        self.update_tools_combo()
        self.refresh_tools_table()
        self.save_fields_to_file()
        self.recalculate()

    def delete_tool_from_dashboard(self):
        selected_row = self.table_tools.currentRow()
        if selected_row < 0: return
        item = self.table_tools.item(selected_row, 0)
        if item:
            tool_name = item.text()
            del self.tools_db[tool_name]
            self.update_tools_combo()
            self.refresh_tools_table()
            self.save_fields_to_file()
            self.recalculate()

    def update_tools_combo(self):
        self.combo_tools.blockSignals(True)
        self.combo_tools.clear()
        for t_name, t_info in self.tools_db.items():
            self.combo_tools.addItem(f"{t_name} ({t_info['width']}m)", t_name)
        self.combo_tools.blockSignals(False)

    def refresh_tools_table(self):
        self.table_tools.setRowCount(0)
        for row_idx, (t_name, t_info) in enumerate(self.tools_db.items()):
            self.table_tools.insertRow(row_idx)
            self.table_tools.setItem(row_idx, 0, QTableWidgetItem(t_name))
            self.table_tools.setItem(row_idx, 1, QTableWidgetItem(t_info.get("type", "-")))
            self.table_tools.setItem(row_idx, 2, QTableWidgetItem(f"{t_info['width']} m"))

    def on_tool_selected(self):
        tool_key = self.combo_tools.currentData()
        if tool_key and tool_key in self.tools_db:
            width = self.tools_db[tool_key]["width"]
            self.lbl_selected_width.setText(f"Larghezza Lavoro Attrezzo: {width} m")
            self.recalculate()

    # --------------------------------------------------------------------------
    # CALCOLO E CONTROLLI
    # --------------------------------------------------------------------------
    def create_poly(self, coords_lat_lon):
        utm_pts = [transformer.transform(lon, lat) for lat, lon in coords_lat_lon]
        return Polygon(utm_pts)

    def on_speed_changed(self, val):
        self.canvas_single.set_speed(val)

    def rename_current_field(self):
        old_name = self.combo_fields.currentText()
        if not old_name: return
        new_name, ok = QInputDialog.getText(self, "Rinomina Campo", "Nuovo nome del campo:", text=old_name)
        if ok and new_name and new_name != old_name:
            self.fields_db[new_name] = self.fields_db.pop(old_name)
            idx = self.combo_fields.currentIndex()
            self.combo_fields.setItemText(idx, new_name)
            self.save_fields_to_file()
            self.recalculate()

    def delete_current_field(self):
        field_name = self.combo_fields.currentText()
        if not field_name: return
        
        reply = QMessageBox.question(self, "Conferma Eliminazione", 
                                     f"Sei sicuro di voler eliminare definitivamente '{field_name}'?",
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        
        if reply == QMessageBox.StandardButton.Yes:
            del self.fields_db[field_name]
            idx = self.combo_fields.currentIndex()
            self.combo_fields.removeItem(idx)
            self.save_fields_to_file()
            self.recalculate()

    def on_field_changed(self):
        self.recalculate()

    def recalculate(self):
        active_name = self.combo_fields.currentText()
        if not active_name or active_name not in self.fields_db:
            self.canvas_global.update_data(self.fields_db)
            self.canvas_single.update_data(self.fields_db)
            self.table_history.setRowCount(0)
            self.lbl_calculated_info.setText("Lunghezza Tracciato: 0 m | Consumo: 0.0 L")
            return

        poly = self.fields_db[active_name]["poly"]
        
        tool_key = self.combo_tools.currentData()
        width = self.tools_db[tool_key]["width"] if tool_key in self.tools_db else 6.0

        swaths, trajectory = AgricultureEngine.calculate_optimal_route(poly, width)

        total_meters = sum(LineString(s).length for s in swaths)
        
        trac_key = self.combo_tractors.currentData()
        cons_lh = self.tractors_db[trac_key]["consumption_lh"] if trac_key in self.tractors_db else 18.0
        
        speed_kmh = 8.0
        hours_needed = (total_meters / 1000.0) / speed_kmh
        calculated_fuel = round(hours_needed * cons_lh, 1)

        self.lbl_calculated_info.setText(f"Tracciato: {total_meters:.0f} m | Consumo Stimato: {calculated_fuel} L")

        self.canvas_global.update_data(self.fields_db, active_name)
        self.canvas_single.update_data(self.fields_db, active_name, swaths, trajectory, width)
        self.update_history_table(active_name)

    def start_work_session(self):
        self.tabs.setCurrentIndex(1)
        self.canvas_single.start_simulation()
        
        active_name = self.combo_fields.currentText()
        if not active_name: return
        
        date_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        work_name = self.input_work_name.text().strip() or "Lavorazione Generica"
        
        tool_key = self.combo_tools.currentData()
        tool_disp = tool_key if tool_key else "Attrezzo Generico"
        
        trac_key = self.combo_tractors.currentData()
        trac_disp = trac_key if trac_key else "Trattore Generico"

        poly = self.fields_db[active_name]["poly"]
        width = self.tools_db[tool_key]["width"] if tool_key in self.tools_db else 6.0
        swaths, _ = AgricultureEngine.calculate_optimal_route(poly, width)
        total_meters = sum(LineString(s).length for s in swaths)
        
        cons_lh = self.tractors_db[trac_key]["consumption_lh"] if trac_key in self.tractors_db else 18.0
        hours_needed = (total_meters / 1000.0) / 8.0
        calculated_fuel = round(hours_needed * cons_lh, 1)
        
        entry = {
            "date": date_str, 
            "work": work_name,
            "tractor": trac_disp,
            "tool": f"{tool_disp} ({width}m)", 
            "fuel": f"{calculated_fuel} L"
        }
        self.fields_db[active_name]["history"].append(entry)
        self.save_fields_to_file()
        self.update_history_table(active_name)

    def update_history_table(self, field_name):
        history = self.fields_db[field_name]["history"]
        self.table_history.setRowCount(0)
        for row_idx, item in enumerate(history):
            self.table_history.insertRow(row_idx)
            self.table_history.setItem(row_idx, 0, QTableWidgetItem(item["date"]))
            self.table_history.setItem(row_idx, 1, QTableWidgetItem(item.get("work", "Lavorazione")))
            self.table_history.setItem(row_idx, 2, QTableWidgetItem(item.get("tractor", "-")))
            self.table_history.setItem(row_idx, 3, QTableWidgetItem(item["tool"]))
            self.table_history.setItem(row_idx, 4, QTableWidgetItem(item["fuel"]))

    def handle_udp_packet(self, pkt):
        event = pkt.get("event")
        
        if event == "START" or event == "NEW_FIELD":
            self.incoming_gps_pts = []
            self.canvas_global.incoming_pts = []
            self.canvas_global.update()
            
        elif event == "DATA":
            lat, lon = pkt["lat"], pkt["lon"]
            x, y = transformer.transform(lon, lat)
            self.incoming_gps_pts.append((x, y))
            self.canvas_global.incoming_pts = self.incoming_gps_pts
            self.canvas_global.update()
            
        elif event == "STOP":
            if len(self.incoming_gps_pts) >= 3:
                new_name = f"Campo {len(self.fields_db) + 1} (GPS Rilevato)"
                new_poly = Polygon(self.incoming_gps_pts)
                
                colors = [QColor("#8b5cf6"), QColor("#f59e0b"), QColor("#ec4899"), QColor("#10b981")]
                chosen_color = colors[len(self.fields_db) % len(colors)]
                
                self.fields_db[new_name] = {
                    "poly": new_poly,
                    "color": chosen_color,
                    "history": []
                }
                
                self.incoming_gps_pts = []
                self.canvas_global.incoming_pts = []
                
                self.combo_fields.blockSignals(True)
                self.combo_fields.addItem(new_name)
                self.combo_fields.setCurrentText(new_name)
                self.combo_fields.blockSignals(False)
                
                self.save_fields_to_file()
                self.recalculate()

    # --- SALVATAGGIO JSON (CAMPI + ATTREZZI + TRATTORI) ---
    def save_fields_to_file(self):
        fields_data = {}
        for name, f_data in self.fields_db.items():
            coords = list(f_data["poly"].exterior.coords)
            fields_data[name] = {
                "coords_utm": coords,
                "color_hex": f_data["color"].name(),
                "history": f_data["history"]
            }
            
        data_to_save = {
            "fields": fields_data,
            "tools": self.tools_db,
            "tractors": self.tractors_db
        }
        with open(SAVE_FILE, "w") as f:
            json.dump(data_to_save, f, indent=4)

    def load_fields_from_file(self):
        default_fields = {
            "Campo 1 - Il Podere": {
                "poly": self.create_poly([(45.4642, 9.1900), (45.4643, 9.1940), (45.4660, 9.1938), (45.4659, 9.1898)]),
                "color": QColor("#1d4ed8"),
                "history": []
            },
            "Campo 2 - Le Vigne": {
                "poly": self.create_poly([(45.4670, 9.1950), (45.4690, 9.1955), (45.4692, 9.1980), (45.4680, 9.1981)]),
                "color": QColor("#047857"),
                "history": []
            }
        }
        default_tools = {
            "Barra Diserbo Gaspardo": {"type": "Diserbo", "width": 6.0},
            "Aratro 3 Vomeri": {"type": "Aratura", "width": 3.0},
            "Seminatrice Maschio": {"type": "Semina", "width": 4.5}
        }
        default_tractors = {
            "John Deere 6155R": {"consumption_lh": 18.0},
            "New Holland T7": {"consumption_lh": 16.5},
            "Fendt 724 Vario": {"consumption_lh": 15.0}
        }

        if not os.path.exists(SAVE_FILE):
            return default_fields, default_tools, default_tractors
        
        try:
            with open(SAVE_FILE, "r") as f:
                raw_data = json.load(f)
                
            fields_raw = raw_data.get("fields", {})
            tools_db = raw_data.get("tools", default_tools)
            tractors_db = raw_data.get("tractors", default_tractors)
            
            fields_db = {}
            for name, f_info in fields_raw.items():
                poly = Polygon(f_info["coords_utm"])
                fields_db[name] = {
                    "poly": poly,
                    "color": QColor(f_info["color_hex"]),
                    "history": f_info["history"]
                }
            return (fields_db if fields_db else default_fields), tools_db, tractors_db
        except Exception:
            return default_fields, default_tools, default_tractors

    def closeEvent(self, event):
        self.save_fields_to_file()
        self.udp_thread.stop()
        event.accept()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())