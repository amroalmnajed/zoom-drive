# Single-process model: run ONLY one process (either web OR worker) against a given DATA_DIR.
# Running both simultaneously on shared local storage causes conflicting polling and state locks.
web: python -u bot_runtime.py --bot
worker: python -u bot_runtime.py --bot
health: python health_check.py
