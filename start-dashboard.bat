@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 股票市場與 ETF 追蹤儀表板

echo ==========================================
echo   股票市場與 ETF 追蹤儀表板
echo   Stock ^& ETF Dashboard
echo ==========================================
echo.
echo [1/2] 啟動本機伺服器中...
echo 網址：http://127.0.0.1:8000/
echo.
echo 提示：
echo - 關閉此視窗或按 Ctrl+C 可停止伺服器
echo - 若首次執行失敗，請先安裝套件：
echo   python -m pip install -r requirements.txt
echo.

REM 等待後自動開啟瀏覽器（背景執行，不阻塞伺服器啟動）
start "" cmd /c "ping -n 3 127.0.0.1 >nul & start "" "http://127.0.0.1:8000/""

python -m uvicorn main:app --host 127.0.0.1 --port 8000
if errorlevel 1 (
  echo.
  echo [啟動失敗] 請確認 Python 與套件已安裝。
  echo 可執行：python -m pip install -r requirements.txt
  echo.
  pause
)
