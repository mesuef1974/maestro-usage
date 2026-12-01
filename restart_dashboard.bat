@echo off
rem إعادة تشغيل خادم ميزان (127.0.0.1:8790): يوقف العملية التي تسمع على المنفذ ثم يشغّل run_tokens_dashboard.bat
chcp 65001 >nul
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8790"
cd /d "%~dp0"
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }"
timeout /t 2 /nobreak >nul
rem الاستدعاء بالمسار الكامل: طرفية تطبيق Claude تضبط NoDefaultCurrentDirectoryInExePath=1 فلا يبحث cmd في المجلد الحالي،
rem فأوقف السكربت الخادم ولم يجد سكربت التشغيل وبقي ميزان متوقّفًا (2026-12-01).
call "%~dp0run_tokens_dashboard.bat" %PORT%
