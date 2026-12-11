export AGEHA_LANG = en
export AGEHA_SETTINGS_DIR = /nonexistent/ageha-test-settings

verify:
	set -eu; d="$$(mktemp -d)"; trap 'rm -rf "$$d"' EXIT; export AGEHA_FACTS_DIR="$$d"; \
	python3 -m py_compile agentkit/*.py agenthygiene/*.py agenttrace/*.py ageha/*.py agentoptimize/*.py hooks/*.py tests/*.py adapters/*.py bin/ageha-agent bin/automode-off; \
	(cd hooks && python3 -m unittest discover -s . -q); \
	(cd tests && python3 -m unittest discover -s . -q); \
	bin/ageha eval
