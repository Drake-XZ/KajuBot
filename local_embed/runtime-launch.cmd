@echo off
setlocal
set "ROOT=%~dp0"
if not exist "%ROOT%logs" mkdir "%ROOT%logs"
"%ROOT%venv\Scripts\infinity_emb.exe" v2 ^
  --model-id BAAI/bge-m3 ^
  --model-id BAAI/bge-reranker-v2-m3 ^
  --host 127.0.0.1 ^
  --port 7997 ^
  --device cuda ^
  --dtype float16 ^
  --batch-size 8 ^
  --engine torch ^
  --no-compile ^
  --no-bettertransformer ^
  --log-level warning >> "%ROOT%logs\server.stdout.log" 2>> "%ROOT%logs\server.stderr.log"
