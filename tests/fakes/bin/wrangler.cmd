@echo off
rem test fake (tests/fakes/bin/wrangler.py): see tests/fakes/bins.py
if not defined FAKE_BINS_PYTHON set FAKE_BINS_PYTHON=python
"%FAKE_BINS_PYTHON%" "%~dp0wrangler.py" %*
exit /b %ERRORLEVEL%
