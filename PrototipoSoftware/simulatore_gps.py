import socket
import time
import json
import numpy as np

UDP_IP = "127.0.0.1"
UDP_PORT = 5005
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

def generate_random_field_corners():
    # Posizione casuale vicina alle coordinate di Milano
    lat_center = 45.46420 + np.random.uniform(-0.03, 0.03)
    lon_center = 9.19000 + np.random.uniform(-0.03, 0.03)
    
    num_vertices = np.random.randint(4, 7)
    angles = np.sort(np.random.uniform(0, 2 * np.pi, num_vertices))
    radii = np.random.uniform(0.0015, 0.0035, num_vertices)
    
    corners = []
    for angle, r in zip(angles, radii):
        d_lat = r * np.sin(angle)
        d_lon = r * np.cos(angle)
        corners.append((lat_center + d_lat, lon_center + d_lon))
        
    corners.append(corners[0]) # Chiusura perimetro
    return corners

def generate_interpolated_path(corners, steps_per_segment=10):
    path = []
    for i in range(len(corners) - 1):
        lat1, lon1 = corners[i]
        lat2, lon2 = corners[i+1]
        lats = np.linspace(lat1, lat2, steps_per_segment)
        lons = np.linspace(lon1, lon2, steps_per_segment)
        for lat, lon in zip(lats, lons):
            path.append((lat, lon))
    return path

# 1. Notifica INIZIO NUOVO CAMPO
sock.sendto(json.dumps({"event": "START"}).encode('utf-8'), (UDP_IP, UDP_PORT))
time.sleep(0.3)

# 2. Invio Punti GPS del Perimetro
field_corners = generate_random_field_corners()
path_points = generate_interpolated_path(field_corners, steps_per_segment=10)

print(f"📡 Invio in corso di un nuovo campo GPS ({len(path_points)} punti)...")

for lat, lon in path_points:
    pkt = {
        "event": "DATA",
        "lat": round(lat, 6),
        "lon": round(lon, 6)
    }
    sock.sendto(json.dumps(pkt).encode('utf-8'), (UDP_IP, UDP_PORT))
    print(f"Inviato -> Lat: {pkt['lat']}, Lon: {pkt['lon']}")
    time.sleep(0.15) # Frequenza invio rapida

# 3. Notifica FINE CAMPO (Richiesta dalla GUI per registrare il campo)
sock.sendto(json.dumps({"event": "STOP"}).encode('utf-8'), (UDP_IP, UDP_PORT))
print("✅ Campo inviato con successo! Controlla l'app.")