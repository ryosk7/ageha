export AGEHA_LANG = en
export AGEHA_SETTINGS_DIR = /nonexistent/ageha-test-settings
export AGEHA_MODELS_OVERLAY = /nonexistent/ageha-test-overlay

verify:
	set -eu; unset AGEHA_REPORT AGEHA_IN_TAB AGEHA_CALLER_PID; py="$${AGEHA_VENV:-$$HOME/.local/share/ageha/venv}/bin/python"; \
	if [ ! -x "$$py" ]; then echo "make verify: LangGraph venv not found at $$py; run \`ageha setup\` first" >&2; exit 1; fi; \
	f="$$("$$py" -c 'from agentkit import modelfacts; print(modelfacts.root())')"; \
	d="$$(mktemp -d)"; trap 'rm -rf "$$d"' EXIT; export AGEHA_FACTS_DIR="$$d"; \
	"$$py" -m py_compile agentkit/*.py agenthygiene/*.py agenttrace/*.py ageha/*.py agentoptimize/*.py hooks/*.py tests/*.py adapters/*.py bin/ageha-agent bin/automode-off; \
	"$$py" tools/ptest.py --facts "$$f" hooks; \
	"$$py" tools/ptest.py --facts "$$f" tests; \
	bin/ageha eval
