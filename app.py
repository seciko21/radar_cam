import socket
import cv2
import json
from flask import Flask, render_template, Response, jsonify, send_from_directory
import time
from collections import deque
import threading
import os
import datetime
import numpy as np
from pathlib import Path
import psycopg2
import asyncio
import websockets

# --- Network Configuration ---
# ⚠️ CAMBIAR ESTOS VALORES (Son IPs externas a Docker, no necesitan cambio)
CAMERA_IP = '192.168.4.36'
CAMERA_PORT = 3000
AXIS_CAMERA_URL = "rtsp://root:mfmssmcl@192.168.4.36/axis-media/media.amp" 

# --- Global Data Buffers and Storage ---
speed_buffer = deque(maxlen=50)
last_frame = None
lock = threading.Lock()
capture_folder = Path('/app/captures')
max_storage_gb = 10

os.makedirs(capture_folder, exist_ok=True)

# --- Database Connection and Setup ---
def get_db_connection():
    # MODIFICACIÓN PARA DOCKER: Usar el nombre del servicio 'db' como host
    conn = psycopg2.connect(
        host='db', 
        database='postgres',
        user='postgres',
        password='mysecretpassword'
    )
    return conn

def setup_database():
    while True:
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS captures (
                    id SERIAL PRIMARY KEY,
                    filename VARCHAR(255) NOT NULL,
                    speed INTEGER NOT NULL,
                    timestamp TIMESTAMP NOT NULL
                );
            """)
            conn.commit()
            cur.close()
            conn.close()
            print("Base de datos y tabla 'captures' configuradas.")
            break
        except Exception as e:
            print(f"Error al configurar la base de datos: {e}. Reintentando en 5 segundos...")
            time.sleep(5)

# --- Function to manage storage space and save to DB ---
def get_folder_size(folder):
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                total_size += os.path.getsize(fp)
            except OSError:
                # Ignorar archivos no accesibles
                continue
    return total_size

def capture_image(frame, speed):
    timestamp_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"capture_{timestamp_str}_{speed}kmh.jpg"
    filepath = capture_folder / filename
    
    current_size_gb = get_folder_size(capture_folder) / (1024**3)
    if current_size_gb >= max_storage_gb:
        print("Almacenamiento de 10GB alcanzado. Eliminando la captura más antigua.")
        try:
            oldest_file = min(os.listdir(capture_folder), key=lambda x: os.path.getctime(os.path.join(capture_folder, x)))
            os.remove(os.path.join(capture_folder, oldest_file))
        except ValueError:
            # Lista vacía, no hay nada que borrar
            pass
        except OSError as e:
            print(f"Error al intentar eliminar el archivo más antiguo: {e}")

    cv2.imwrite(str(filepath), frame)
    
    # Save capture metadata to the database
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO captures (filename, speed, timestamp) VALUES (%s, %s, %s)",
            (filename, speed, datetime.datetime.now())
        )
        conn.commit()
        cur.close()
        conn.close()
        print(f"Captura guardada en la base de datos: {filename}")
    except Exception as e:
        print(f"Error al guardar en la base de datos: {e}")

# --- Data Processing Thread (Radar) ---
def process_data():
    while True:
        client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client_socket.settimeout(1.0)
        try:
            client_socket.connect((CAMERA_IP, CAMERA_PORT))
            print("Conexión exitosa al radar.")
            
            while True:
                try:
                    data_raw = client_socket.recv(4)
                    if data_raw and len(data_raw) == 4:
                        # Asumiendo el protocolo de radar 0xFC, 0xFA, [velocidad], [checksum/fin]
                        if data_raw[0] == 0xFC and data_raw[1] == 0xFA:
                            speed_value = data_raw[2]
                            if 5 <= speed_value <= 255:
                                with lock:
                                    speed_buffer.append(speed_value)
                                
                                # Realizar la captura de imagen
                                with lock:
                                    if last_frame is not None:
                                        # Convertir bytes JPEG a imagen OpenCV
                                        frame_np = cv2.imdecode(np.frombuffer(last_frame, np.uint8), cv2.IMREAD_COLOR)
                                        # Solo capturar si el frame es válido
                                        if frame_np is not None:
                                            capture_image(frame_np, speed_value)
                        
                except (socket.timeout, socket.error) as e:
                    print(f"Error en la comunicación con el radar: {e}. Reintentando conexión...")
                    break # Salir del bucle interno para intentar reconectar
                except Exception as e:
                    print(f"Error inesperado en el hilo de datos: {e}")
                    break
        
        except socket.error as e:
            print(f"Error al conectar al radar: {e}. Reintentando en 5 segundos...")
            time.sleep(5)

# --- Video Stream Thread ---
def generate_frames():
    global last_frame
    cap = cv2.VideoCapture(AXIS_CAMERA_URL)
    if not cap.isOpened():
        print("Error: No se pudo conectar a la cámara Axis. Asegúrate de que la URL es correcta y el contenedor tiene acceso a la red externa.")
        # Retornar un frame de error si no puede conectar
        yield (b'--frame\r\n'
               b'Content-Type: text/plain\r\n\r\n' + b'ERROR: CAMARA NO CONECTADA' + b'\r\n')
        return
        
    while True:
        ret, frame = cap.read()
        if not ret:
            print("Error: No se pudo recibir un frame. Reintentando...")
            time.sleep(1) # Pequeña espera antes de reintentar
            continue
        
        # Codificar el frame a JPEG
        ret, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        if not ret:
            continue

        frame_bytes = buffer.tobytes()
        with lock:
            last_frame = frame_bytes # Guardar el frame para el hilo del radar
        
        # Devolver el frame para el stream M-JPEG
        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
        
    cap.release()

# --- Flask App Setup ---
app = Flask(__name__)

# --- WebSockets Data Server ---
async def websocket_handler(websocket):
    print("WebSocket client connected.")
    while True:
        with lock:
            # Enviar la última velocidad (o 0 si no hay datos)
            speed = speed_buffer[-1] if speed_buffer else 0
            data = {"speed": speed}
            try:
                await websocket.send(json.dumps(data))
            except websockets.exceptions.ConnectionClosed:
                print("WebSocket connection closed.")
                break
        await asyncio.sleep(0.5)

async def start_websocket_server():
    # Usar '0.0.0.0' para que sea accesible desde fuera del contenedor
    server = await websockets.serve(websocket_handler, "0.0.0.0", 5678) 
    await server.wait_closed()

# --- Flask Routes ---
# Suponiendo que tienes los archivos HTML en la carpeta 'templates'
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/captures')
def captures():
    return render_template('captures.html')

@app.route('/video_feed')
def video_feed():
    return Response(generate_frames(), mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/data_feed')
def data_feed():
    with lock:
        return jsonify(list(speed_buffer))

@app.route('/history_data')
def history_data():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT filename, speed, timestamp FROM captures ORDER BY timestamp DESC")
        data = cur.fetchall()
        cur.close()
        conn.close()
        
        history = [{'filename': row[0], 'speed': row[1], 'timestamp': row[2].strftime("%Y-%m-%d %H:%M:%S")} for row in data]
        return jsonify(history)
    except Exception as e:
        print(f"Error al obtener historial de la base de datos: {e}")
        return jsonify([])
        
@app.route('/captures/<filename>')
def serve_capture(filename):
    return send_from_directory(capture_folder, filename)

@app.route('/download_data/<filename>')
def download_data(filename):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT speed FROM captures WHERE filename = %s", (filename,))
        data = cur.fetchone()
        cur.close()
        conn.close()

        if data:
            speed = data[0]
            content = f"Velocidad: {speed} km/h\n"
            
            return Response(
                content,
                mimetype="text/plain",
                headers={"Content-disposition": f"attachment; filename=velocidad_{speed}kmh.txt"}
            )
        else:
            return jsonify({"error": "Data not found"}), 404
            
    except Exception as e:
        print(f"Error downloading data: {e}")
        return jsonify({"error": "Internal Server Error"}), 500

# --- Main Execution ---
if __name__ == '__main__':
    setup_database()
    
    # Iniciar el servidor de WebSockets en un hilo separado
    websocket_thread = threading.Thread(target=asyncio.run, args=(start_websocket_server(),), daemon=True)
    websocket_thread.start()
    
    # Iniciar el hilo de procesamiento de datos del radar
    data_thread = threading.Thread(target=process_data, daemon=True)
    data_thread.start()
    
    # Iniciar la aplicación Flask
    # Usar '0.0.0.0' para ser accesible desde fuera del contenedor
    app.run(host='0.0.0.0', port=5000)