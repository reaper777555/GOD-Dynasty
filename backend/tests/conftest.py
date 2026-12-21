"""Always import application modules under an isolated test configuration."""
import os

for key in list(os.environ):
    if key.startswith("GOD_"):
        os.environ.pop(key)
