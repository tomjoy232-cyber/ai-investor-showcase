.PHONY: ci serve test validate-runtime validate-static

ci: test validate-static validate-runtime

serve:
	python3 scripts/dashboard_server.py

test:
	python3 -m unittest discover -s tests

validate-static:
	node --check dashboard/app.js
	PYTHONPYCACHEPREFIX=/tmp/ai-investor-pycache python3 -m compileall -q scripts tests

validate-runtime:
	python3 scripts/preflight.py
