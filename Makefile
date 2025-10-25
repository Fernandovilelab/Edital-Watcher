# Makefile para o projeto Streamlit Edital Watcher
# -------------------------------------------------
# Comandos principais:
#   make install   → instala dependências
#   make run       → executa o app Streamlit

# -------------------------------------------------

APP_FILE = streamlit_edital_watcher.py
DATA_DIR = data
SNAPSHOT_DIR = $(DATA_DIR)/snapshots
CONFIG_FILE = $(DATA_DIR)/sites.json

PYTHON = python3
PIP = pip3

install:
	@echo "[Instalando dependências...]"
	$(PIP) install -r requirements.txt

run:    clean
	@echo "[Iniciando aplicação Streamlit...]"
	python3 -m streamlit run $(APP_FILE)

clean:
	rm -rf __pycache__ lib/__pycache__ pages/__pycache__ .streamlit/*.logs

