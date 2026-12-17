SHELL := /bin/zsh
.PHONY: install install-desktop install-asr dev dev-sim dev-electron test dmg dmg-fast

VENV := backend/.venv
PYTHON := $(VENV)/bin/python
UVICORN := $(VENV)/bin/uvicorn
RUFF := $(VENV)/bin/ruff
MYPY := $(VENV)/bin/mypy
PYTEST := $(VENV)/bin/pytest

DEV_PKGS := pytest pytest-asyncio ruff mypy

install:
	@echo "installing backend deps from backend/requirements.txt"
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --python 3.12 $(VENV); \
		uv pip install --python $(PYTHON) -r backend/requirements.txt $(DEV_PKGS); \
	else \
		python3.12 -m venv $(VENV); \
		$(PYTHON) -m pip install --upgrade pip; \
		$(PYTHON) -m pip install -r backend/requirements.txt $(DEV_PKGS); \
	fi
	cd frontend && npm install
	cd desktop && npm install

install-desktop:
	cd desktop && npm install

install-asr:
	@echo "installing optional local ASR deps from backend/requirements-asr.txt"
	@if command -v uv >/dev/null 2>&1; then \
		uv pip install --python $(PYTHON) -r backend/requirements-asr.txt; \
	else \
		$(PYTHON) -m pip install -r backend/requirements-asr.txt; \
	fi

dev:
	@pids=$$(lsof -tiTCP:8791 -tiTCP:5175 -sTCP:LISTEN,CLOSED 2>/dev/null); if [ -n "$$pids" ]; then kill -9 $$pids 2>/dev/null || true; sleep 0.3; fi
	@trap 'trap - INT TERM EXIT; kill 0 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT; \
	(cd backend && LIVE_CUT_MODE=real LIVE_CUT_PORT=8791 LIVE_CUT_DATA_DIR=~/.live-stream-cut-dev LIVE_CUT_UPDATE_REPO=superwiko/live-stream-cut ../${UVICORN} app.main:app --host 127.0.0.1 --port 8791 --reload --reload-dir app --timeout-graceful-shutdown 3) & \
	(cd frontend && LIVE_CUT_API_PORT=8791 npx vite --host 127.0.0.1 --port 5175) & \
	wait

dev-sim:
	@pids=$$(lsof -tiTCP:8791 -tiTCP:5175 -sTCP:LISTEN,CLOSED 2>/dev/null); if [ -n "$$pids" ]; then kill -9 $$pids 2>/dev/null || true; sleep 0.3; fi
	@trap 'trap - INT TERM EXIT; kill 0 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT; \
	(cd backend && LIVE_CUT_MODE=sim LIVE_CUT_PORT=8791 LIVE_CUT_DATA_DIR=~/.live-stream-cut-sim LIVE_CUT_UPDATE_REPO=superwiko/live-stream-cut ../${UVICORN} app.main:app --host 127.0.0.1 --port 8791 --reload --reload-dir app --timeout-graceful-shutdown 3) & \
	(cd frontend && LIVE_CUT_API_PORT=8791 npx vite --host 127.0.0.1 --port 5175) & \
	wait

dev-electron:
	@if [ ! -x desktop/node_modules/.bin/electron ]; then \
		echo "ERROR: desktop dependencies missing. Run 'make install-desktop' first." >&2; \
		exit 1; \
	fi
	@pids=$$(lsof -tiTCP:8791 -tiTCP:5175 -sTCP:LISTEN,CLOSED 2>/dev/null); if [ -n "$$pids" ]; then kill -9 $$pids 2>/dev/null || true; sleep 0.3; fi
	@trap 'trap - INT TERM EXIT; kill 0 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT; \
	(cd backend && LIVE_CUT_MODE=real LIVE_CUT_PORT=8791 LIVE_CUT_DATA_DIR=~/.live-stream-cut-dev LIVE_CUT_UPDATE_REPO=superwiko/live-stream-cut ../${UVICORN} app.main:app --host 127.0.0.1 --port 8791 --reload --reload-dir app --timeout-graceful-shutdown 3) & \
	(cd frontend && LIVE_CUT_API_PORT=8791 npx vite --host 127.0.0.1 --port 5175) & \
	(cd desktop && LIVE_CUT_DEV_URL=http://127.0.0.1:5175 LIVE_CUT_API_URL=http://127.0.0.1:8791 LIVE_CUT_DATA_DIR=~/.live-stream-cut-dev ./node_modules/.bin/electron .)

test:
	cd backend && ../${RUFF} check app tests
	cd backend && ../${MYPY} --strict app/services app/core app/config.py app/db app/repositories
	cd backend && ../${PYTEST}
	cd frontend && npm run lint && npm run typecheck && npm run build

dmg: test
	./scripts/build_dmg.sh

dmg-fast:
	./scripts/build_dmg.sh
