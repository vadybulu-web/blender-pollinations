import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "tests"), os.path.join(ROOT, "blender_scripts"), os.path.join(ROOT, "coze")):
    if p not in sys.path:
        sys.path.insert(0, p)
