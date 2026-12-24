"""N-228: the agent as a Windows program, without Docker and without administrator rights.

One executable, installed for the current user. Parts:
- place: where everything lives; link: the hub address and the node key, encrypted for this Windows user;
- setup: install, repair and remove; work: the agent itself; guard: keeps it running and applies updates;
- window: what the person sees; main: the command line.
"""
