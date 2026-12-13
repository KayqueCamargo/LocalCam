@echo off
rem Abre o LocalCam sem deixar janela preta aberta. O navegador abre sozinho quando estiver pronto.
cd /d "%~dp0"
where pyw >nul 2>nul && (start "" pyw app.py & exit /b)
py app.py
pause
