@echo off
rem Demarre le service room-lights sans fenetre.
for %%I in ("%~dp0.") do set "HERE=%%~fI"
start "" "C:\Users\sanch\AppData\Local\Programs\Python\Python312\pythonw.exe" "%HERE%\service.py"
