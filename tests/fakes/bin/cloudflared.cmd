@echo off
rem test fake (tests/fakes/bin/cloudflared.py): see tests/fakes/bins.py
if not defined FAKE_BINS_PYTHON set FAKE_BINS_PYTHON=python
"%FAKE_BINS_PYTHON%" "%~dp0cloudflared.py" %*
exit /b %ERRORLEVEL%
