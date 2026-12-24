@echo off
setlocal enabledelayedexpansion
REM RAG MCP Server - Docker setup (Phase 1)
REM Builds the image, generates a docker config (container paths), indexes all
REM sibling projects, and wires up mcp.json to launch the server via docker.
REM
REM Requires: Docker Desktop. No local Python needed.
REM
REM Usage:
REM   setup-docker.bat
REM   setup-docker.bat --src D:\SomeOtherFolder
REM   setup-docker.bat --repo D:\GitHub\pow-mcp-rag-new
REM   setup-docker.bat --image my-rag
REM   setup-docker.bat --data-volume my-rag-data
REM   setup-docker.bat --server-name my-rag --src D:\Projects --image my-rag
REM   setup-docker.bat --no-cache
REM
REM Default image, data volume and MCP server names: docker\defaults.env.
REM --image without --data-volume uses <image>-data as the data volume.
REM
REM Env var fallbacks (used only if the matching flag isn't passed):
REM   set SRC=D:\SomeOtherFolder

echo === RAG MCP Server - Docker Setup ===
echo.

REM Capture the script's own folder BEFORE any argument parsing/shifting,
REM so a stray shift can never corrupt it (see: the E:\OneDrive incident).
set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"

REM Parse optional arguments
set "SERVER_NAME_ARG="
set "SRC_ARG="
set "REPO_ARG="
set "IMAGE_ARG="
set "VOLUME_ARG="
set NO_CACHE=0
:parse_args
if "%~1"=="" goto end_parse
if /i "%~1"=="--server-name" (
    set "SERVER_NAME_ARG=%~2"
    shift /1
    shift /1
    goto parse_args
)
if /i "%~1"=="--src" (
    set "SRC_ARG=%~2"
    shift /1
    shift /1
    goto parse_args
)
if /i "%~1"=="--repo" (
    set "REPO_ARG=%~2"
    shift /1
    shift /1
    goto parse_args
)
if /i "%~1"=="--image" (
    set "IMAGE_ARG=%~2"
    shift /1
    shift /1
    goto parse_args
)
if /i "%~1"=="--data-volume" (
    set "VOLUME_ARG=%~2"
    shift /1
    shift /1
    goto parse_args
)
if /i "%~1"=="--no-cache" (
    set NO_CACHE=1
    shift
    goto parse_args
)
shift /1
goto parse_args
:end_parse

REM Resolve REPO_PATH: --repo overrides, else the script's own folder
if not "%REPO_ARG%"=="" (
    for %%I in ("%REPO_ARG%") do set "REPO_PATH=%%~fI"
) else (
    set "REPO_PATH=%SCRIPT_DIR%"
)

REM Resolve PROJECTS_ROOT: --src overrides, else SRC env var, else parent of repo
if not "%SRC_ARG%"=="" (
    for %%I in ("%SRC_ARG%") do set "PROJECTS_ROOT=%%~fI"
) else if not "%SRC%"=="" (
    for %%I in ("%SRC%") do set "PROJECTS_ROOT=%%~fI"
) else (
    for %%I in ("%REPO_PATH%\..") do set "PROJECTS_ROOT=%%~fI"
)

if not exist "%REPO_PATH%" (
    echo ERROR: Repo path does not exist: %REPO_PATH%
    pause
    exit /b 1
)
if not exist "%PROJECTS_ROOT%" (
    echo ERROR: PROJECTS_ROOT does not exist: %PROJECTS_ROOT%
    pause
    exit /b 1
)

REM Default names from docker\defaults.env (KEY=VALUE lines, # comments).
set "DEFAULTS_FILE=%SCRIPT_DIR%\docker\defaults.env"
if not exist "%DEFAULTS_FILE%" (
    echo ERROR: Deployment names not found: %DEFAULTS_FILE%
    pause
    exit /b 1
)
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%DEFAULTS_FILE%") do set "DEF_%%A=%%B"

REM Resolve the names: a flag overrides the default.
if not "%IMAGE_ARG%"=="" (
    set "IMAGE_NAME=%IMAGE_ARG%"
) else (
    set "IMAGE_NAME=%DEF_IMAGE_NAME%"
)
set "IMAGE_TAG=%IMAGE_NAME%:%DEF_IMAGE_TAG%"
if not "%VOLUME_ARG%"=="" (
    set "DATA_VOLUME=%VOLUME_ARG%"
) else if not "%IMAGE_ARG%"=="" (
    set "DATA_VOLUME=%IMAGE_ARG%-data"
) else (
    set "DATA_VOLUME=%DEF_DATA_VOLUME%"
)
if not "%SERVER_NAME_ARG%"=="" (
    set "SERVER_NAME=%SERVER_NAME_ARG%"
) else (
    set "SERVER_NAME=%DEF_MCP_SERVER_NAME%"
)

set "PROJECTS_FWD=%PROJECTS_ROOT:\=/%"
set "REPO_FWD=%REPO_PATH:\=/%"
set "MCP_JSON=%USERPROFILE%\.kiro\settings\mcp.json"
set "FAILED_ARGS="

echo Detected PROJECTS_ROOT: %PROJECTS_ROOT%
echo Repo path:            %REPO_PATH%
echo Image:                %IMAGE_TAG%
echo Data volume:          %DATA_VOLUME%
echo MCP server name:      %SERVER_NAME%
echo.

REM Verify Docker is available
docker version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Docker not found or not running. Start Docker Desktop and retry.
    pause
    exit /b 1
)

echo [1/4] Building image %IMAGE_TAG% ...
if "%NO_CACHE%"=="1" (
    echo WARNING: No cache build activated.
    docker build --no-cache -t %IMAGE_TAG% "%REPO_PATH%"
) else (
    docker build -t %IMAGE_TAG% "%REPO_PATH%"
)
if errorlevel 1 (
    echo ERROR: Docker build failed.
    pause
    exit /b 1
)

echo.
echo [2/4] Discovering projects (container paths under /projects) ...
docker run --rm ^
    -v "%PROJECTS_FWD%:/projects:ro" ^
    -v "%DATA_VOLUME%:/app/data" ^
    %IMAGE_TAG% ^
    python scripts/setup_discover.py /projects --config /app/data/config.yaml --list
if errorlevel 1 set "FAILED_ARGS=--failed discovery"

echo.
set "SELECTION=all"
set /p "SELECTION=Select folders to index (comma-separated numbers, 'all', or 'none') [all]: "

docker run --rm ^
    -v "%PROJECTS_FWD%:/projects:ro" ^
    -v "%DATA_VOLUME%:/app/data" ^
    %IMAGE_TAG% ^
    python scripts/setup_discover.py /projects --config /app/data/config.yaml --select "%SELECTION%"
if errorlevel 1 (
    echo WARNING: Discovery had issues.
    set "FAILED_ARGS=--failed discovery"
)

echo.
echo [3/4] Indexing selected projects into volume %DATA_VOLUME% ...
REM Messages of the indexer show the command of this run (rag_mcp/commands.py).
REM Delayed expansion keeps characters such as & in the folder name inside the value.
set "INDEX_COMMAND=docker run --rm -v \"!PROJECTS_FWD!:/projects:ro\" -v !DATA_VOLUME!:/app/data !IMAGE_TAG! rag-mcp index"
docker run --rm ^
    -v "%PROJECTS_FWD%:/projects:ro" ^
    -v "%DATA_VOLUME%:/app/data" ^
    -e "RAG_INDEX_COMMAND=!INDEX_COMMAND!" ^
    %IMAGE_TAG% ^
    rag-mcp index
if errorlevel 1 (
    echo WARNING: Indexing had issues. Review the output above.
    set "FAILED_ARGS=!FAILED_ARGS! --failed indexing"
)

echo.
echo [4/4] Updating mcp.json for Kiro (docker command) ...
set "MCP_STATUS=skipped"
if exist "%USERPROFILE%\.kiro" (
    if not exist "%USERPROFILE%\.kiro\settings" mkdir "%USERPROFILE%\.kiro\settings"
    docker run --rm ^
        -v "%USERPROFILE%\.kiro:/hostkiro" ^
        %IMAGE_TAG% ^
        python scripts/setup_mcp_config.py --docker ^
            --projects-dir "%PROJECTS_FWD%" ^
            --image %IMAGE_TAG% ^
            --data-volume %DATA_VOLUME% ^
            --out /hostkiro/settings/mcp.json ^
            --server-name %SERVER_NAME%
    if errorlevel 1 (
        set "MCP_STATUS=failed"
    ) else (
        set "MCP_STATUS=written"
    )
) else (
    echo [skip] Kiro not detected ^(~/.kiro not found^), skipping mcp.json update.
)

REM One summary for both setup scripts (scripts/setup_summary.py, spec R7).
echo.
docker run --rm --entrypoint python %IMAGE_TAG% scripts/setup_summary.py ^
    --image "%IMAGE_TAG%" ^
    --data-volume "%DATA_VOLUME%" ^
    --projects-root "%PROJECTS_FWD%" ^
    --server-name "%SERVER_NAME%" ^
    --mcp-json "%MCP_JSON%" ^
    --mcp-status !MCP_STATUS! !FAILED_ARGS!
set "SETUP_EXIT=!ERRORLEVEL!"
echo.
pause
exit /b %SETUP_EXIT%
