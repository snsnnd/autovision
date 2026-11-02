@echo off
rem VisionCLI: unified command line for MVP / PCP / QApp.
rem Usage: mvpcli <group> <command> [options]     e.g.  mvpcli status
rem ASCII only in this file - cmd.exe parses it with the OEM codepage.
setlocal
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
python -m mvpcli %*
exit /b %ERRORLEVEL%
