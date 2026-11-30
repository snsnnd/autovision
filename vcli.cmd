@echo off
setlocal
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
python -m vision_cli %*
exit /b %ERRORLEVEL%
