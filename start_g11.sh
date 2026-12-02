#!/bin/bash
cd /home/gary/projects/G11 || exit 1
source /home/gary/projects/venv/bin/activate

# Start G11 Controller in background
nice -n -5 python3 g11_gui.py &
G11_PID=$!
