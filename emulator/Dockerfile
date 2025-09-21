# emulator/Dockerfile

# Start from an official, minimal Node.js image
FROM node:18-slim

# Install Java, which is required by the Firestore emulator, and clean up
RUN apt-get update && apt-get install -y default-jre-headless --no-install-recommends && rm -rf /var/lib/apt/lists/*

# Install the Firebase CLI tools globally inside the image
RUN npm install -g firebase-tools

# Set the working directory
WORKDIR /app