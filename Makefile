export AGEHA_LANG = en
export AGEHA_SETTINGS_DIR = /nonexistent/ageha-test-settings
export AGEHA_MODELS_OVERLAY = /nonexistent/ageha-test-overlay

verify:
	set -eu; py="$${AGEHA_VENV:-$$HOME/.local/share/ageha/venv}/bin/python"; \
	if [ ! -x "$$py" ]; then echo "make verify: LangGraph venv not found at $$py; run \`ageha setup\` first" >&2; exit 1; fi; \
	d="$$(mktemp -d)"; trap 'rm -rf "$$d"' EXIT; export AGEHA_FACTS_DIR="$$d"; \
	"$$py" -m py_compile agentkit/*.py agenthygiene/*.py agenttrace/*.py ageha/*.py agentoptimize/*.py hooks/*.py tests/*.py adapters/*.py bin/ageha-agent bin/automode-off; \
	(cd hooks && "$$py" -m unittest discover -s . -q); \
	(cd tests && "$$py" -c 'import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT}); os.execv(sys.executable, [sys.executable, "-m", "unittest", "discover", "-s", ".", "-q"])'); \
	bin/ageha eval
