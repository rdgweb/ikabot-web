"""What every way of running the agent shares: the game sessions and the registered runners (N-228: no broker here)."""
import runners  # noqa: F401 - registers every runner
from sessions import SessionManager

sessions = SessionManager()
