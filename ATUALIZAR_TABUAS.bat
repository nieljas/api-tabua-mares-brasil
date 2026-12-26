@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title Atualizar Tabuas de Mare

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY=python"
python --version >nul 2>nul
if errorlevel 1 (
  py -3 --version >nul 2>nul
  if errorlevel 1 (
    echo ERRO: Python 3 nao encontrado. Instale o Python 3.12 e tente novamente.
    echo.
    pause
    exit /b 1
  )
  set "PY=py -3"
)

echo Atualizando as tabuas de mare (janela de 2 anos)...
echo.
%PY% "scripts\atualizar_tabuas.py" %*
set "CODIGO=%ERRORLEVEL%"
echo.
if "%CODIGO%"=="0" (
  echo Atualizacao concluida.
) else (
  echo Falha na atualizacao ^(codigo %CODIGO%^). Veja as mensagens acima.
)
echo.
pause
exit /b %CODIGO%
