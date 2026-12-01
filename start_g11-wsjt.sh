#!/bin/bash
cd /home/gary/projects/G11 || exit 1
source /home/gary/projects/venv/bin/activate

# Start G11 Controller in background
python g11_gui.py &
G11_PID=$!

# Give CAT server (port 4532) and virtual audio sinks 1.5s to initialize
sleep 1.5

# Launch WSJT-X in foreground; clean up G11 GUI when WSJT-X closes
wsjtx
kill $G11_PID 2>/dev/null
