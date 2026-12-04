#!/bin/bash
# Hackathon demo: start the server and expose it through an ngrok tunnel.
# Warning: the tunnel makes the server public, and it has no login.
echo "Starting Samaritan..."
cd "$(dirname "$0")"
python -m samaritan.main &
SERVER_PID=$!
echo "Server running at localhost:8001"
echo "Starting ngrok tunnel..."
ngrok http 8001
kill $SERVER_PID
