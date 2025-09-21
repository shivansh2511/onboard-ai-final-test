#!/bin/sh

# Exit immediately if a command exits with a non-zero status.
set -e

# --- Print a debug message to be 100% sure the variable is set ---
echo "ENTRYPOINT: Verifying FIRESTORE_EMULATOR_HOST is set to: $FIRESTORE_EMULATOR_HOST"

# Start the Firebase emulators in the background
firebase emulators:start --project=jobintro-ai --only=functions,firestore &

# Wait for a few seconds to ensure the emulators have time to initialize
sleep 15

# Start the Gunicorn server.
# The 'exec' command is crucial: it replaces the shell process with the Gunicorn process.
# This makes Gunicorn the main process (PID 1) of the container, which is a best practice
# and ensures it correctly handles signals and environment variables.
exec gunicorn --workers 1 --threads 8 --timeout 0 --bind 0.0.0.0:8081 main:app