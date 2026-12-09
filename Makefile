verify:
	python3 -m py_compile agentkit/*.py agenthygiene/*.py agenttrace/*.py ageha/*.py agentoptimize/*.py hooks/*.py tests/*.py
	cd hooks && python3 -m unittest discover -s . -q
	cd tests && python3 -m unittest discover -s . -q
	bin/agent-hygiene check
	bin/ageha eval
