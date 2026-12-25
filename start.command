#!/bin/bash
# Double-click on a Mac to start DataCheckup.
cd "$(dirname "$0")" || exit 1
URL=http://localhost:8000
# Its own folder, so it doesn't clash with a .venv made on Windows.
PY=.venv-mac/bin/python

fail() {
  echo "$1"
  read -r -p "Press Enter to close."
  exit 1
}
answers() { curl -fs -m 2 http://127.0.0.1:8000/api/health >/dev/null 2>&1; }

# Already running? Then just open it.
if answers; then open "$URL"; exit 0; fi

if [ ! -x "$PY" ]; then
  echo "Setting up for the first time. This needs the internet and takes a few minutes."
  command -v python3 >/dev/null 2>&1 || fail "Python was not found. Install Python 3.9 or newer from python.org, then run this again."
  python3 -m venv .venv-mac || fail "Could not set up Python. Read the messages above."
fi
if ! "$PY" -c "import uvicorn, fastapi, pandas, pyarrow, openpyxl, multipart" >/dev/null 2>&1; then
  "$PY" -m pip install -r requirements.txt -c constraints.txt || fail "Could not install. Read the messages above."
fi

# Open the browser as soon as the app answers.
(for _ in $(seq 60); do answers && { open "$URL"; break; }; sleep 1; done) &

echo "DataCheckup is starting. Keep this window open. Close it to stop the app."
"$PY" -m uvicorn server.main:app || fail "The app stopped with an error. Read the messages above."
