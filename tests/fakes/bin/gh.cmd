@echo off
rem test fake (tests/fakes/bin/gh.py): see tests/fakes/bins.py
if not defined FAKE_BINS_PYTHON set FAKE_BINS_PYTHON=python
"%FAKE_BINS_PYTHON%" "%~dp0gh.py" %*
exit /b %ERRORLEVEL%
