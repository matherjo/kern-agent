"""PyInstaller entry point — fixes relative import issue when built as binary."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from local_agent.main import main
main()
