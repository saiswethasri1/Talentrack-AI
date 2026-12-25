@echo off
cd /d "%~dp0"
set PY=python
where py >nul 2>nul && set PY=py
%PY% -c "import flask" 2>nul || %PY% -m pip install flask
echo Keep this window open while you use Talentrack AI.
%PY% app.py
pause
