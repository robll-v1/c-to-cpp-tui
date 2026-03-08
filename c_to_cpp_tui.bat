@echo off
cd /d %~dp0
python c_to_cpp.py --tui %*
