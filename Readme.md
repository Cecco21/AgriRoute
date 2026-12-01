<div align="center">
<img alt="image" src="https://github.com/Cecco21/AgriRoute/blob/main/Immagini/Logo%20AgriRoute.jpg" />

![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)
![Status](https://img.shields.io/badge/Status-Completed-success.svg)

**Università di Bologna** • *Gestione dell'Innovazione dei Progetti* • **Prof. Laura Toschi**

---

### 👥 Team di Sviluppo

**Luca Biasco** • **Lorenzo Amorosa** • **Francesco Moretti** • **Emanuele Coacci** • **Davide Gianessi**

---
### 🎓 Contesto Accademico

**Corso:** Gestione dell'Innovazione dei Progetti  
**Docente:** Prof. Laura Toschi  
**Università:** Alma Mater Studiorum - Università di Bologna  
**Anno Accademico:** 2026/2027
</div>


## ✨ Caratteristiche Principali
- **Ottimizzazione geometrica dei percorsi:** calcola automaticamente le passate parallele allineate al lato più lungo dell'appezzamento (corsie alterne), minimizzando le manovre a vuoto a fondo campo e riducendo i consumi di carburante.
- **Rilievo ostacoli e terreno 3D:** acquisisce perimetri, ostacoli fissi (alberi, tralicci, pozzi) e dislivelli altimetrici, generando traiettorie sicure con deviazione automatica attorno agli ingombri.
- **Visualizzazione interattiva 2D e 3D:** offre una mappa satellitare aziendale 2D e una vista dedicata 3D con inclinazione, rotazione, zoom e simulazione animata del trattore al lavoro.
- **Gestione flotta e registro storico:** consente di associare trattori (con relativo consumo orario) e attrezzi (con larghezza operativa) a ogni intervento, calcolando distanza, dislivello, litri consumati e risparmio ottenuto rispetto alla lavorazione classica a capezzagna.
- **Emulatore hardware integrato:** include il modulo `scatola.py` per simulare la raccolta dati in campo della scatola magnetica ESP32 e lo scarico pacchetti via Wi-Fi verso l'applicazione aziendale.

## 🛠️ Tecnologie
- **Linguaggio:** Python 3.10+
- **Interfaccia grafica (GUI):** PyQt6
- **Calcolo geometrico e geospaziale:** Shapely, PyProj (conversione coordinate WGS84 / UTM), NumPy
- **Comunicazione e persistenza:** Socket UDP su rete locale (sincronizzazione tra simulatore ESP32 e dashboard) e database locali in formato JSON (`azienda_agricola.json`, `esp32_fields_db.json`, `esp32_flash_memory.json`)

## 🚀 Installazione e Utilizzo
1. **Installazione delle dipendenze:** con Python 3.10+ installato, posiziona il file `requirements.txt` nella cartella principale ed esegui da terminale:
   ```bash
   pip install -r requirements.txt
2. **Avvio dei due moduli:** apri due terminali nella cartella del progetto ed esegui in parallelo
   ```bash
   python agriRoute.py
   python scatola.py
3. **Simulazione in campo:** nella finestra `scatola5.py` seleziona o genera un campo casuale ed esegui una registrazione (Registra Perimetro o Lavorazione Ottimizzata).
4. **Trasmissione e analisi in azienda:** premi Rientra in Azienda (Invia Dati all'App) per inviare i pacchetti via socket UDP locale; su `agriRoute5.py` associa trattore e attrezzo, visualizza il percorso nella scheda Campo Dedicato 3D e verifica i litri risparmiati nello Storico.
