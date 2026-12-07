@echo off
cd /d "%~dp0"
set "NODE_EXE=C:\Users\Phi PC\.gemini\antigravity\scratch\node\node-v22.14.0-win-x64\node.exe"
if not exist "%NODE_EXE%" (
    set "NODE_EXE=node"
)
echo Dang khoi chay Cong Tai Admin...
echo Chép file can tai vao thu muc: %~dp0downloads
echo Nhan Ctrl+C de dung server.
"%NODE_EXE%" "%~dp0server.js"
pause
