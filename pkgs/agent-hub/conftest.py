import os

# Tests never scan his live `tmux -L valerie` server; they pass private servers explicitly.
os.environ["AGENT_HUB_EXTRA_TMUX"] = ""
