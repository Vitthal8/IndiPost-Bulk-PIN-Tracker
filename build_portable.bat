@echo off
title PIN Code Finder - Portable Build
echo ========================================
echo   India PIN Code Finder - Portable Build
echo ========================================
echo.

:: Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Please install Python 3.9+ and add to PATH.
    pause
    exit /b 1
)

:: Install/upgrade dependencies
echo [1/4] Installing dependencies...
pip install customtkinter requests pyinstaller --quiet
if errorlevel 1 (
    echo [ERROR] pip install failed.
    pause
    exit /b 1
)
echo Done.
echo.

:: Clean previous build
echo [2/4] Cleaning old build files...
if exist build     rmdir /s /q build
if exist dist      rmdir /s /q dist
if exist __pycache__ rmdir /s /q __pycache__
if exist PinCodeFinder.spec del /q PinCodeFinder.spec
echo Done.
echo.

:: Build EXE with PyInstaller
echo [3/4] Building EXE (this takes 1-3 minutes)...
pyinstaller ^
    --noconfirm ^
    --onedir ^
    --windowed ^
    --name "PinCodeFinder" ^
    --icon NONE ^
    --collect-all customtkinter ^
    --hidden-import customtkinter ^
    --hidden-import requests ^
    --hidden-import threading ^
    --hidden-import concurrent.futures ^
    --hidden-import csv ^
    --hidden-import queue ^
    pincode_finder.py

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed. See above for details.
    pause
    exit /b 1
)
echo Done.
echo.

:: Create portable ZIP
echo [4/4] Creating portable ZIP...
if exist "PinCodeFinder_Portable.zip" del /q "PinCodeFinder_Portable.zip"

:: Use PowerShell to ZIP
powershell -Command "Compress-Archive -Path 'dist\PinCodeFinder\*' -DestinationPath 'PinCodeFinder_Portable.zip' -Force"

if errorlevel 1 (
    echo [WARN] ZIP creation failed via PowerShell. Folder is still available at dist\PinCodeFinder\
) else (
    echo Done.
    echo.
    echo ========================================
    echo  BUILD SUCCESSFUL!
    echo ========================================
    echo  Portable ZIP : PinCodeFinder_Portable.zip
    echo  Folder       : dist\PinCodeFinder\
    echo  Run directly : dist\PinCodeFinder\PinCodeFinder.exe
    echo ========================================
)

echo.
pause
