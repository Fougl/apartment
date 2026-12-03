@echo off
rem Log the Airbnb invoice robot in to Airbnb: a Chrome window opens, log in, then close it.
"%USERPROFILE%\.pyenv\pyenv-win\versions\apartment\Scripts\python.exe" "%~dp0airbnb_invoice.py" --login
