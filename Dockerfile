# Usa una imagen base de Python con Debian, adecuada para instalar dependencias.
FROM python:3.10-slim

# Instalar dependencias del sistema necesarias para OpenCV y psycopg2
# - build-essential y pkg-config son para compilar paquetes.
# - libpq-dev es para psycopg2 (PostgreSQL).
# - libsm6, libxrender1, libfontconfig1 son dependencias comunes de OpenCV.
# - libglib2.0-0 es una dependencia común de muchas bibliotecas gráficas.
RUN apt-get update && apt-get install -y \
    build-essential \
    pkg-config \
    libpq-dev \
    libsm6 \
    libxrender1 \
    libfontconfig1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Establecer el directorio de trabajo dentro del contenedor
WORKDIR /app

# Copiar el archivo de requerimientos para instalar dependencias primero
# Esto optimiza el caché de Docker
COPY requirements.txt .

# Instalar las dependencias de Python
# NOTA: opencv-python puede tener problemas, a veces es necesario opencv-python-headless
RUN pip install --no-cache-dir -r requirements.txt

# Copiar el resto de la aplicación
COPY . .

# Crear el directorio de capturas, si no existe.
# Ya está en el código, pero es buena práctica de Docker.
RUN mkdir -p /app/captures

# Exponer los puertos que usará la aplicación:
# 5000: Servidor Flask HTTP
# 5678: Servidor WebSockets
EXPOSE 5000
EXPOSE 5678

# Comando para ejecutar la aplicación cuando se inicia el contenedor
CMD ["python", "app.py"]