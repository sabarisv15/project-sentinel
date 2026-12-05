# Sentinel — local dev (no Docker needed)
PY ?= $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)
LLM_WRAP ?=
PORT ?= 8000
export SENTINEL_API_PORT ?= $(PORT)

.PHONY: venv dev dev-noapi api test demo eval stop clean dashboard

venv:
	python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt

dev:            ## services + chaos + loadgen + collector + api (Ctrl-C stops all)
	$(LLM_WRAP) $(PY) -m sentinel.supervisor

dev-noapi:      ## everything except the API (run `make api` separately)
	SENTINEL_NO_API=1 $(PY) -m sentinel.supervisor

api:
	$(LLM_WRAP) $(PY) -m uvicorn sentinel.api:app --port $(PORT) --no-proxy-headers

test:
	$(PY) -m pytest -q

demo:           ## inject a fault and watch Sentinel self-heal (needs `make dev` running)
	$(PY) -m services.demo $(or $(FAULT),db_pool_exhaustion) $(SVC)

eval:
	$(PY) -m eval.run

dashboard:
	cd dashboard && npm ci && npm run build

stop:
	-pkill -f "sentinel.supervisor" ; sleep 1; pkill -f "services.run" ; pkill -f "sentinel.collector"; pkill -f "services.loadgen"; pkill -f "services.chaos"; true

clean:
	rm -rf var/
