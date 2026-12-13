@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
title TradingBot - Update
set "SSHCLIENT=%SystemRoot%\System32\OpenSSH\ssh.exe"
if not exist "%SSHCLIENT%" (
  echo Установите клиент OpenSSH в дополнительных компонентах Windows.
  goto failed
)
rem The downloadable copy sets TB_HOST locally. Never store an SSH password here.
if not defined TB_HOST set /p "TB_HOST=IP или имя VPS: "
set TB_HOST 2>nul | "%SystemRoot%\System32\findstr.exe" /i /r /x "TB_HOST=[a-z0-9][a-z0-9.-]*" >nul
if errorlevel 1 (
  echo Укажите только IPv4 или имя сервера.
  goto failed
)
echo Сервер root@%TB_HOST%   Порт 22   Папка /opt/TradingBot
echo При первом входе сверьте отпечаток ключа с консолью хостинга.
echo Ввод пароля SSH не отображается. Проверка и сборка могут занять несколько минут.
rem Pin the updater itself. The target release must contain this commit.
set "PIN=9100644267b2793322dfa168f414857dc7383fea"
set "REMOTE=set -eu; umask 077; cd /opt/TradingBot; export GIT_TERMINAL_PROMPT=0;"
set "REMOTE=%REMOTE% git cat-file -e %PIN% 2>/dev/null || git fetch --no-tags --no-recurse-submodules https://github.com/Strelych/TradingBot.git %PIN%;"
set "REMOTE=%REMOTE% d=$(mktemp -d /run/tradingbot-update.XXXXXXXXXX); git show %PIN%:ops/update.py > $d/update.py;"
set "REMOTE=%REMOTE% git show %PIN%:ops/launch-update.sh > $d/launch.sh; exec bash $d/launch.sh %PIN%"
"%SSHCLIENT%" -T -p 22 -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=4 -o ForwardAgent=no -o ForwardX11=no -o ClearAllForwardings=yes -o StrictHostKeyChecking=ask -o HostKeyAlgorithms=ssh-ed25519 root@%TB_HOST% "%REMOTE%"
if errorlevel 1 goto failed
echo Проверка завершена. Обновите страницу панели в браузере.
pause
exit /b 0

:failed
echo Обновление не подтверждено. Посмотрите вывод выше.
echo ROLLBACK OK означает, что прежняя версия снова работает.
echo При обрыве связи проверьте состояние службы tradingbot-update на VPS.
pause
exit /b 1
